#!/usr/bin/env python3
import argparse
import csv
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple, Set

from google.cloud import compute_v1
from google.cloud import resourcemanager_v3


def parse_boolish(v: Optional[str]) -> Optional[bool]:
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return None


def project_serial_port_enabled(project: compute_v1.Project) -> Optional[bool]:
    md = project.common_instance_metadata
    if not md or not md.items:
        return None
    for it in md.items:
        if it.key == "serial-port-enable":
            return parse_boolish(it.value)
    return None


def instance_serial_port_enabled(inst: compute_v1.Instance) -> Optional[bool]:
    md = inst.metadata
    if not md or not md.items:
        return None
    for it in md.items:
        if it.key == "serial-port-enable":
            return parse_boolish(it.value)
    return None


def get_default_compute_sa(project_obj: compute_v1.Project) -> Tuple[str, str]:
    default_sa = getattr(project_obj, "default_service_account", None)
    if isinstance(default_sa, str) and default_sa.strip():
        return default_sa.strip(), "field"

    proj_num = getattr(project_obj, "id", None)
    if proj_num is not None:
        return f"{proj_num}-compute@developer.gserviceaccount.com", "derived"

    return "", "unknown"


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
        print(f"[DEBUG] Excluded folder subtree size: {len(excluded)}")
        for f in sorted(excluded):
            print(f"[DEBUG] excluded folder: {f}")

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
            print(f"[DEBUG] Visiting parent: {parent}")

        try:
            for project in list_child_projects(projects_client, parent):
                if project.project_id and project.project_id not in seen_projects:
                    seen_projects.add(project.project_id)
                    discovered_projects.append(project.project_id)
                    if debug:
                        print(f"[DEBUG] project: {project.project_id} (parent={parent})")
        except Exception as e:
            print(f"[WARN] Cannot list projects under {parent}: {e}", file=sys.stderr)

        try:
            for folder in list_child_folders(folders_client, parent):
                folder_name = folder.name
                if folder_name in excluded_folders:
                    if debug:
                        print(f"[DEBUG] skip excluded folder subtree: {folder_name}")
                    continue
                queue.append(folder_name)
        except Exception as e:
            print(f"[WARN] Cannot list folders under {parent}: {e}", file=sys.stderr)

    discovered_projects.sort()
    return discovered_projects


_thread_local = threading.local()


def get_compute_clients() -> Tuple[compute_v1.InstancesClient, compute_v1.ProjectsClient]:
    """
    One client set per worker thread.
    """
    if not hasattr(_thread_local, "instances_client"):
        _thread_local.instances_client = compute_v1.InstancesClient()
        _thread_local.projects_client = compute_v1.ProjectsClient()
    return _thread_local.instances_client, _thread_local.projects_client


def process_project(project_id: str, debug: bool = False) -> Tuple[str, List[Dict[str, Any]], int]:
    """
    Returns: (project_id, rows, instance_count)
    """
    instances_client, compute_projects_client = get_compute_clients()

    if debug:
        print(f"[DEBUG] Start project {project_id}")

    try:
        proj = compute_projects_client.get(project=project_id)
    except Exception as e:
        print(f"[WARN] Cannot fetch Compute project info for {project_id}: {e}", file=sys.stderr)
        return project_id, [], 0

    default_sa, default_sa_source = get_default_compute_sa(proj)
    if debug:
        proj_num = getattr(proj, "id", None)
        print(f"[DEBUG] project={project_id} project_number(id)={proj_num}")
        print(f"[DEBUG] project={project_id} default_service_account={getattr(proj, 'default_service_account', None)}")
        print(f"[DEBUG] project={project_id} default_sa_used={default_sa} (source={default_sa_source})")

    proj_serial = None
    try:
        proj_serial = project_serial_port_enabled(proj)
    except Exception as e:
        if debug:
            print(f"[DEBUG] Cannot read project common metadata in {project_id}: {e}")

    rows: List[Dict[str, Any]] = []
    count = 0

    try:
        agg = instances_client.aggregated_list(project=project_id)
    except Exception as e:
        print(f"[WARN] Cannot list instances in {project_id}: {e}", file=sys.stderr)
        return project_id, [], 0

    for zone_key, resp in agg:
        if not resp.instances:
            continue

        zone_name = zone_key.split("/")[-1] if zone_key else ""

        for inst in resp.instances:
            count += 1
            inst_id = str(inst.id) if inst.id is not None else ""
            name = inst.name or ""

            sa_emails = []
            if inst.service_accounts:
                for sa in inst.service_accounts:
                    if sa.email:
                        sa_emails.append(sa.email)
            sa_used = ",".join(sa_emails) if sa_emails else ""

            is_default = bool(default_sa and any(e == default_sa for e in sa_emails))

            inst_serial = instance_serial_port_enabled(inst)
            effective_serial = inst_serial if inst_serial is not None else proj_serial
            serial_str = "true" if effective_serial else "false"

            rows.append({
                "project": project_id,
                "zone": zone_name,
                "instance_name": name,
                "instance_id": inst_id,
                "service_account": sa_used,
                "default_service_account": default_sa,
                "is_using_default_service_account": "true" if is_default else "false",
                "serial_port_enabled": serial_str,
            })

    return project_id, rows, count


def main():
    ap = argparse.ArgumentParser(
        description=(
            "List all Compute Engine VMs across all projects in a GCP organization, "
            "with optional excluded folder(s), in parallel."
        )
    )
    ap.add_argument("--org-id", required=True, help="Organization ID (e.g. 123456789012)")
    ap.add_argument(
        "--exclude-folder",
        action="append",
        default=[],
        help="Folder ID to exclude. Can be repeated.",
    )
    ap.add_argument("--csv-out", default="../csvs/list_vms.csv")
    ap.add_argument("--workers", type=int, default=12, help="Number of parallel workers (default: 12)")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    if args.workers < 1:
        raise RuntimeError("--workers must be >= 1")

    projects = list_active_projects_in_org(
        org_id=args.org_id,
        exclude_folder_ids=args.exclude_folder,
        debug=args.debug,
    )

    print(f"[INFO] Loaded {len(projects)} projects from organization {args.org_id}")
    if args.exclude_folder:
        print(f"[INFO] Excluding folder subtree(s): {', '.join(args.exclude_folder)}")
    print(f"[INFO] Parallel workers: {args.workers}")

    rows: List[Dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_to_project = {
            executor.submit(process_project, project_id, args.debug): project_id
            for project_id in projects
        }

        for idx, future in enumerate(as_completed(future_to_project), start=1):
            project_id = future_to_project[future]
            try:
                finished_project, project_rows, count = future.result()
                rows.extend(project_rows)
                print(f"[INFO] ({idx}/{len(projects)}) Project: {finished_project} | Instances found: {count}")
            except Exception as e:
                print(f"[WARN] Unexpected error while processing {project_id}: {e}", file=sys.stderr)

    rows.sort(key=lambda r: (r["project"], r["zone"], r["instance_name"]))

    with open(args.csv_out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=[
            "project",
            "zone",
            "instance_name",
            "instance_id",
            "service_account",
            "default_service_account",
            "is_using_default_service_account",
            "serial_port_enabled",
        ])
        w.writeheader()
        w.writerows(rows)

    print(f"\n[DONE] Rows: {len(rows)}")
    print(f"[DONE] CSV : {args.csv_out}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        sys.exit(1)