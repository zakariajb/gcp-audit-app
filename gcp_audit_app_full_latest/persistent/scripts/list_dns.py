#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple, Set

import google.auth
from google.api_core import exceptions as gexc
from google.cloud import dns
from google.cloud import resourcemanager_v3


# ----------------------------
# Retry utilities (quota-safe)
# ----------------------------

RETRYABLE_EXCEPTIONS = (
    gexc.TooManyRequests,
    gexc.ResourceExhausted,
    gexc.ServiceUnavailable,
    gexc.InternalServerError,
    gexc.DeadlineExceeded,
)


def sleep_with_jitter(seconds: float) -> None:
    time.sleep(random.random() * seconds)


def call_with_backoff(
    fn,
    *,
    max_attempts: int = 8,
    initial_delay: float = 1.0,
    max_delay: float = 60.0,
    retry_on: Tuple[type, ...] = RETRYABLE_EXCEPTIONS,
):
    delay = initial_delay
    attempt = 1
    while True:
        try:
            return fn()
        except retry_on:
            if attempt >= max_attempts:
                raise
            sleep_with_jitter(delay)
            delay = min(max_delay, delay * 2)
            attempt += 1


# ----------------------------
# Helpers
# ----------------------------

_print_lock = threading.Lock()


def eprint(msg: str) -> None:
    with _print_lock:
        print(msg, file=sys.stderr, flush=True)


def jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def s(x: Any) -> str:
    return "" if x is None else str(x)


def normalize_folder_name(folder_id: str) -> str:
    folder_id = str(folder_id).strip()
    if folder_id.startswith("folders/"):
        return folder_id
    return f"folders/{folder_id}"


def normalize_org_name(org_id: str) -> str:
    org_id = str(org_id).strip()
    if org_id.startswith("organizations/"):
        return org_id
    return f"organizations/{org_id}"


# ----------------------------
# Resource Manager discovery
# ----------------------------

def list_child_folders(
    folders_client: resourcemanager_v3.FoldersClient,
    parent: str,
) -> List[resourcemanager_v3.Folder]:
    req = resourcemanager_v3.ListFoldersRequest(parent=parent)
    return list(folders_client.list_folders(request=req))


def list_child_projects(
    projects_client: resourcemanager_v3.ProjectsClient,
    parent: str,
) -> List[resourcemanager_v3.Project]:
    req = resourcemanager_v3.ListProjectsRequest(parent=parent)
    return list(projects_client.list_projects(request=req))


def collect_excluded_folders(
    folders_client: resourcemanager_v3.FoldersClient,
    exclude_folder_ids: List[str],
    debug: bool = False,
) -> Set[str]:
    excluded: Set[str] = set()
    queue = [normalize_folder_name(x) for x in exclude_folder_ids]

    while queue:
        current = queue.pop(0)
        if current in excluded:
            continue
        excluded.add(current)

        for child in list_child_folders(folders_client, current):
            if child.name not in excluded:
                queue.append(child.name)

    if debug:
        eprint(f"[DEBUG] Excluded folder subtree size: {len(excluded)}")
        for f in sorted(excluded):
            eprint(f"[DEBUG] excluded folder: {f}")

    return excluded


def list_active_projects_in_org(
    org_id: str,
    exclude_folder_ids: List[str],
    debug: bool = False,
) -> List[str]:
    projects_client = resourcemanager_v3.ProjectsClient()
    folders_client = resourcemanager_v3.FoldersClient()

    org_name = normalize_org_name(org_id)
    excluded_folders = collect_excluded_folders(
        folders_client,
        exclude_folder_ids,
        debug=debug,
    )

    discovered_projects: List[str] = []
    seen_projects: Set[str] = set()
    queue = [org_name]

    while queue:
        parent = queue.pop(0)

        if debug:
            eprint(f"[DEBUG] Visiting parent: {parent}")

        try:
            for project in list_child_projects(projects_client, parent):
                if project.project_id and project.project_id not in seen_projects:
                    seen_projects.add(project.project_id)
                    discovered_projects.append(project.project_id)
                    if debug:
                        eprint(f"[DEBUG] project: {project.project_id} (parent={parent})")
        except Exception as e:
            eprint(f"[WARN] Cannot list projects under {parent}: {e}")

        try:
            for folder in list_child_folders(folders_client, parent):
                folder_name = folder.name
                if folder_name in excluded_folders:
                    if debug:
                        eprint(f"[DEBUG] skip excluded folder subtree: {folder_name}")
                    continue
                queue.append(folder_name)
        except Exception as e:
            eprint(f"[WARN] Cannot list folders under {parent}: {e}")

    discovered_projects.sort()
    return discovered_projects


# ----------------------------
# CSV schema
# ----------------------------

CSV_FIELDS = [
    "project_id",
    "zone_name",
    "domain_name",
    "visibility",
    "description",
    "creation_time",
    "name_servers",
    "dnssec_state",
    "dnssec_enabled",
    "dnssec_non_existence",
    "dnssec_key_specs_json",
]


def zone_to_row(project_id: str, z: Dict[str, Any]) -> Dict[str, str]:
    dnssec_cfg = z.get("dnssec_config") or z.get("dnssecConfig") or {}
    dnssec_state = s(dnssec_cfg.get("state")).lower()
    dnssec_enabled = dnssec_state in ("on", "transfer")

    key_specs = dnssec_cfg.get("defaultKeySpecs") or dnssec_cfg.get("default_key_specs") or []
    non_existence = s(dnssec_cfg.get("nonExistence") or dnssec_cfg.get("non_existence"))

    ns = z.get("name_servers") or z.get("nameServers") or []
    ns_join = ",".join([str(x) for x in ns]) if isinstance(ns, list) else s(ns)

    domain = z.get("domain_name") or z.get("dns_name") or z.get("dnsName") or z.get("dnsName".lower())
    return {
        "project_id": project_id,
        "zone_name": s(z.get("zone_name") or z.get("name")),
        "domain_name": s(domain),
        "visibility": s(z.get("visibility")),
        "description": s(z.get("description")),
        "creation_time": s(z.get("creation_time") or z.get("creationTime")),
        "name_servers": ns_join,
        "dnssec_state": dnssec_state,
        "dnssec_enabled": "true" if dnssec_enabled else "false",
        "dnssec_non_existence": non_existence,
        "dnssec_key_specs_json": jdump(key_specs) if key_specs else "",
    }


# ----------------------------
# API calls
# ----------------------------

def list_zones_for_project(project_id: str, creds, timeout_s: float) -> List[Dict[str, Any]]:
    client = dns.Client(project=project_id, credentials=creds)

    def do_list() -> List[Dict[str, Any]]:
        zones: List[Dict[str, Any]] = []
        for zone in client.list_zones():
            zone_name = getattr(zone, "name", None)
            dns_name = getattr(zone, "dns_name", None)
            visibility = getattr(zone, "visibility", None)
            description = getattr(zone, "description", None)
            creation_time = getattr(zone, "created", None) or getattr(zone, "creation_time", None)
            name_servers = getattr(zone, "name_servers", None)

            dnssec_cfg_obj = getattr(zone, "dnssec_config", None)
            dnssec_cfg: Dict[str, Any] = {}
            if dnssec_cfg_obj is not None:
                if isinstance(dnssec_cfg_obj, dict):
                    dnssec_cfg = dnssec_cfg_obj
                else:
                    dnssec_cfg = {
                        "state": getattr(dnssec_cfg_obj, "state", None),
                        "nonExistence": getattr(dnssec_cfg_obj, "non_existence", None) or getattr(dnssec_cfg_obj, "nonExistence", None),
                        "defaultKeySpecs": getattr(dnssec_cfg_obj, "default_key_specs", None) or getattr(dnssec_cfg_obj, "defaultKeySpecs", None),
                    }

            zones.append({
                "zone_name": zone_name,
                "domain_name": dns_name,
                "dns_name": dns_name,
                "visibility": visibility,
                "description": description,
                "creation_time": creation_time,
                "name_servers": name_servers or [],
                "dnssec_config": dnssec_cfg,
            })
        return zones

    return call_with_backoff(do_list)


def worker(project_id: str, creds, timeout_s: float, verbose: bool) -> Tuple[str, Optional[List[Dict[str, Any]]], Optional[str]]:
    try:
        if verbose:
            eprint(f"[START] {project_id}")
        zones = list_zones_for_project(project_id, creds, timeout_s)
        if verbose:
            eprint(f"[OK] {project_id} -> {len(zones)} zones")
        return project_id, zones, None
    except Exception as e:
        if verbose:
            eprint(f"[ERR] {project_id} -> {type(e).__name__}: {e}")
        return project_id, None, f"{type(e).__name__}: {e}"


# ----------------------------
# Main
# ----------------------------

def main() -> int:
    p = argparse.ArgumentParser(description="List Cloud DNS managed zones + domain + DNSSEC (CSV).")
    p.add_argument("--org-id", required=True, help="Organization ID")
    p.add_argument("--exclude-folder", action="append", default=[], help="Folder ID to exclude, repeatable")
    p.add_argument("--workers", type=int, default=12)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--csv-out", default="../csvs/list_dns.csv")
    p.add_argument("--errors", default="errors.jsonl")
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args()

    eprint("Checking credentials…")
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    eprint("Credentials OK.")

    project_ids = list_active_projects_in_org(
        org_id=args.org_id,
        exclude_folder_ids=args.exclude_folder,
        debug=args.verbose,
    )

    if not project_ids:
        eprint(f"No projects found in organization {args.org_id}.")
        return 2

    eprint(f"Projects: {len(project_ids)}")
    if args.exclude_folder:
        eprint(f"Excluded folder subtree(s): {', '.join(args.exclude_folder)}")
    eprint(f"Workers: {args.workers}")

    done_projects = 0
    total_zones = 0
    write_lock = threading.Lock()

    with open(args.csv_out, "w", encoding="utf-8", newline="") as f_csv, open(args.errors, "w", encoding="utf-8") as f_err:
        writer = csv.DictWriter(f_csv, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futures = {ex.submit(worker, pid, creds, args.timeout, args.verbose): pid for pid in project_ids}

            for fut in as_completed(futures):
                project_id = futures[fut]
                _, zones, err = fut.result()
                done_projects += 1

                if err:
                    f_err.write(jdump({"project_id": project_id, "error": err}) + "\n")
                else:
                    assert zones is not None
                    rows = [zone_to_row(project_id, z) for z in zones]
                    with write_lock:
                        for r in rows:
                            writer.writerow(r)
                    total_zones += len(rows)

                if done_projects % 10 == 0 or done_projects == len(project_ids):
                    eprint(f"Progress: {done_projects}/{len(project_ids)} projects, {total_zones} zones written")

    eprint(f"Done. {total_zones} zones written to {args.csv_out}")
    eprint(f"Errors: {args.errors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())