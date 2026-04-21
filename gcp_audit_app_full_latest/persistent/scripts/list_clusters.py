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
from google.cloud import container_v1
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


def s(x: Any) -> str:
    return "" if x is None else str(x)


def jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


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
    "location",
    "name",
    "status",
    "endpoint",
    "master_version",
    "release_channel",
    "autopilot_enabled",
    "private_cluster",
    "network",
    "subnetwork",
    "cluster_ipv4_cidr",
    "services_ipv4_cidr",
    "node_pools_count",
    "node_pools_names",
    "create_time",
    "logging_service",
    "monitoring_service",
    "workload_identity_pool",
]


def cluster_to_row(project_id: str, c: Dict[str, Any]) -> Dict[str, str]:
    full_name = s(c.get("name"))

    location = ""
    if "/locations/" in full_name:
        try:
            location = full_name.split("/locations/", 1)[1].split("/", 1)[0]
        except Exception:
            location = ""

    rc = c.get("releaseChannel") or {}
    release_channel = s(rc.get("channel"))

    autopilot_enabled = False
    ap = c.get("autopilot") or {}
    if isinstance(ap, dict):
        autopilot_enabled = bool(ap.get("enabled", False))

    private_cluster = False
    pc = c.get("privateClusterConfig") or {}
    if isinstance(pc, dict):
        private_cluster = bool(pc.get("enablePrivateNodes", False))

    nps = c.get("nodePools") or []
    node_pool_names = []
    try:
        for np in nps:
            if isinstance(np, dict) and np.get("name"):
                node_pool_names.append(np["name"])
    except Exception:
        pass

    wi_pool = ""
    wi = c.get("workloadIdentityConfig") or {}
    if isinstance(wi, dict):
        wi_pool = s(wi.get("workloadPool"))

    return {
        "project_id": project_id,
        "location": location,
        "name": full_name,
        "status": s(c.get("status")),
        "endpoint": s(c.get("endpoint")),
        "master_version": s(c.get("currentMasterVersion")),
        "release_channel": release_channel,
        "autopilot_enabled": "true" if autopilot_enabled else "false",
        "private_cluster": "true" if private_cluster else "false",
        "network": s(c.get("network")),
        "subnetwork": s(c.get("subnetwork")),
        "cluster_ipv4_cidr": s(c.get("clusterIpv4Cidr")),
        "services_ipv4_cidr": s(c.get("servicesIpv4Cidr")),
        "node_pools_count": s(len(nps)) if isinstance(nps, list) else "",
        "node_pools_names": ",".join(node_pool_names),
        "create_time": s(c.get("createTime")),
        "logging_service": s(c.get("loggingService")),
        "monitoring_service": s(c.get("monitoringService")),
        "workload_identity_pool": wi_pool,
    }


# ----------------------------
# GKE API calls
# ----------------------------

_thread_local = threading.local()


def get_gke_client(creds):
    if not hasattr(_thread_local, "gke_client"):
        _thread_local.gke_client = container_v1.ClusterManagerClient(credentials=creds)
    return _thread_local.gke_client


def list_clusters_for_project(
    gke_client: container_v1.ClusterManagerClient,
    project_id: str,
    timeout_s: float,
) -> List[Dict[str, Any]]:
    parent = f"projects/{project_id}/locations/-"

    def do_list() -> List[Dict[str, Any]]:
        resp = gke_client.list_clusters(request={"parent": parent}, timeout=timeout_s)
        clusters = resp.clusters or []
        return [container_v1.Cluster.to_dict(c) for c in clusters]

    return call_with_backoff(do_list)


def worker(
    creds,
    project_id: str,
    timeout_s: float,
    verbose: bool,
) -> Tuple[str, Optional[List[Dict[str, Any]]], Optional[str]]:
    try:
        if verbose:
            eprint(f"[START] {project_id}")
        gke_client = get_gke_client(creds)
        clusters = list_clusters_for_project(gke_client, project_id, timeout_s)
        if verbose:
            eprint(f"[OK] {project_id} -> {len(clusters)} clusters")
        return project_id, clusters, None
    except Exception as e:
        if verbose:
            eprint(f"[ERR] {project_id} -> {type(e).__name__}: {e}")
        return project_id, None, f"{type(e).__name__}: {e}"


# ----------------------------
# Main
# ----------------------------

def main() -> int:
    p = argparse.ArgumentParser(description="List GKE clusters across all projects in a GCP organization.")
    p.add_argument("--org-id", required=True, help="Organization ID")
    p.add_argument("--exclude-folder", action="append", default=[], help="Folder ID to exclude, repeatable")
    p.add_argument("--workers", type=int, default=12, help="Parallel workers (default: 12)")
    p.add_argument("--timeout", type=float, default=30.0, help="API timeout per call (default: 30s)")
    p.add_argument("--csv-out", default="../csvs/list_clusters.csv", help="Output CSV")
    p.add_argument("--errors", default="errors.jsonl", help="Errors JSONL")
    p.add_argument("--verbose", action="store_true", help="Verbose logs")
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
    total_clusters = 0
    write_lock = threading.Lock()

    with open(args.csv_out, "w", encoding="utf-8", newline="") as f_csv, open(args.errors, "w", encoding="utf-8") as f_err:
        writer = csv.DictWriter(f_csv, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futures = {
                ex.submit(worker, creds, pid, args.timeout, args.verbose): pid
                for pid in project_ids
            }

            for fut in as_completed(futures):
                pid = futures[fut]
                project_id, clusters, err = fut.result()
                done_projects += 1

                if err:
                    f_err.write(jdump({"project_id": project_id, "error": err}) + "\n")
                else:
                    assert clusters is not None
                    rows = [cluster_to_row(project_id, c) for c in clusters]
                    with write_lock:
                        for r in rows:
                            writer.writerow(r)
                    total_clusters += len(rows)

                if done_projects % 10 == 0 or done_projects == len(project_ids):
                    eprint(f"Progress: {done_projects}/{len(project_ids)} projects, {total_clusters} clusters written")

    eprint(f"Done. {total_clusters} clusters written to {args.csv_out}")
    eprint(f"Errors: {args.errors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())