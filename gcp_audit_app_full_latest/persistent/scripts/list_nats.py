#!/usr/bin/env python3
"""
List Cloud NATs (name), routers, projects, networks, and whether logging is enabled.

- Discovers projects automatically from a GCP organization
- Optional excluded folder subtrees
- Parallel execution across projects
- Exponential backoff on quota / transient API errors
- Outputs a CSV file
"""

import argparse
import csv
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Set

from google.api_core import exceptions as gexc
from google.cloud import compute_v1
from google.cloud import resourcemanager_v3


RETRIABLE_EXCEPTIONS = (
    gexc.ResourceExhausted,   # quota exceeded
    gexc.TooManyRequests,     # 429
    gexc.ServiceUnavailable,  # 503
    gexc.DeadlineExceeded,    # timeout
    gexc.InternalServerError, # 500 transient
)

_print_lock = threading.Lock()
_thread_local = threading.local()


def eprint(msg: str) -> None:
    with _print_lock:
        print(msg, file=sys.stderr, flush=True)


def backoff_call(func, *args, max_retries: int = 8, base: float = 1.0, cap: float = 60.0, **kwargs):
    attempt = 0
    while True:
        try:
            return func(*args, **kwargs)
        except RETRIABLE_EXCEPTIONS as e:
            attempt += 1
            if attempt > max_retries:
                raise
            sleep_s = min(cap, base * (2 ** (attempt - 1)))
            sleep_s = random.uniform(0, sleep_s)
            eprint(
                f"[backoff] {type(e).__name__}: {e} -> sleeping {sleep_s:.2f}s "
                f"(attempt {attempt}/{max_retries})"
            )
            time.sleep(sleep_s)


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
        folders_client=folders_client,
        exclude_folder_ids=exclude_folder_ids,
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


def get_routers_client() -> compute_v1.RoutersClient:
    if not hasattr(_thread_local, "routers_client"):
        _thread_local.routers_client = compute_v1.RoutersClient()
    return _thread_local.routers_client


def last_url_segment(url: str) -> str:
    if not url:
        return ""
    return url.rstrip("/").split("/")[-1]


def nat_logging_enabled(nat) -> Optional[bool]:
    log_cfg = None
    if hasattr(nat, "log_config") and nat.log_config is not None:
        log_cfg = nat.log_config
    elif hasattr(nat, "logConfig") and nat.logConfig is not None:
        log_cfg = nat.logConfig

    if log_cfg is None:
        return None

    if hasattr(log_cfg, "enable"):
        return bool(log_cfg.enable)
    return None


def fetch_project_nats(project: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    client = get_routers_client()
    req = compute_v1.AggregatedListRoutersRequest(project=project)

    try:
        agg = backoff_call(
            client.aggregated_list,
            request=req,
            max_retries=8,
            base=1.0,
            cap=60.0,
        )
    except gexc.GoogleAPICallError as e:
        eprint(f"[error] Failed to aggregated-list routers for project={project}: {e}")
        return rows

    for scope, scoped_list in agg:
        routers = getattr(scoped_list, "routers", None) or []
        if not routers:
            continue

        region = ""
        if scope and scope.startswith("regions/"):
            region = scope.split("/", 1)[1]

        for router in routers:
            router_name = router.name
            network_url = getattr(router, "network", "") or ""
            network_name = last_url_segment(network_url)

            nats = getattr(router, "nats", None) or []
            for nat in nats:
                nat_name = getattr(nat, "name", "")
                logging = nat_logging_enabled(nat)
                logging_str = "" if logging is None else ("true" if logging else "false")

                rows.append(
                    {
                        "project": project,
                        "region": region,
                        "router": router_name,
                        "nat": nat_name,
                        "network": network_name,
                        "logging_enabled": logging_str,
                    }
                )

    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Export Cloud NAT inventory to CSV.")
    parser.add_argument("--org-id", required=True, help="Organization ID")
    parser.add_argument("--exclude-folder", action="append", default=[], help="Folder ID to exclude, repeatable")
    parser.add_argument("--csv-out", default="../csvs/list_nats.csv")
    parser.add_argument("--workers", type=int, default=8, help="Parallel workers across projects (default: 12)")
    parser.add_argument("--debug", action="store_true", help="Enable verbose discovery logs")
    args = parser.parse_args()

    if args.workers < 1:
        eprint("[error] --workers must be >= 1")
        return 2

    projects = list_active_projects_in_org(
        org_id=args.org_id,
        exclude_folder_ids=args.exclude_folder,
        debug=args.debug,
    )

    if not projects:
        eprint(f"[error] No projects found in organization {args.org_id}.")
        return 2

    eprint(f"[INFO] Loaded {len(projects)} projects from organization {args.org_id}")
    if args.exclude_folder:
        eprint(f"[INFO] Excluding folder subtree(s): {', '.join(args.exclude_folder)}")
    eprint(f"[INFO] Parallel workers: {args.workers}")

    all_rows: List[Dict[str, str]] = []
    fieldnames = ["project", "region", "router", "nat", "network", "logging_enabled"]

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(fetch_project_nats, p): p for p in projects}

        for idx, fut in enumerate(as_completed(futures), start=1):
            project = futures[fut]
            try:
                rows = fut.result()
                all_rows.extend(rows)
                eprint(f"[INFO] ({idx}/{len(projects)}) Project: {project} | NATs found: {len(rows)}")
            except Exception as e:
                eprint(f"[error] Project task failed project={project}: {e}")

    all_rows.sort(key=lambda r: (r["project"], r["region"], r["router"], r["nat"]))

    with open(args.csv_out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)

    print(f"Wrote {len(all_rows)} NAT rows to {args.csv_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())