#!/usr/bin/env python3
import argparse
import csv
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Iterable, List, Optional, Tuple, Set

from google.api_core import exceptions as gexc
from google.api_core.retry import Retry
from google.cloud import compute_v1
from google.cloud import resourcemanager_v3


RETRYABLE_STATUS = {429, 500, 502, 503, 504}
DEFAULT_MAX_RETRIES = 8
DEFAULT_INITIAL_DELAY = 1.0
DEFAULT_MAX_DELAY = 60.0
DEFAULT_TIMEOUT = 60
DEFAULT_WORKERS = 8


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
        print(f"[DEBUG] Excluded folder subtree size: {len(excluded)}", file=sys.stderr)
        for f in sorted(excluded):
            print(f"[DEBUG] excluded folder: {f}", file=sys.stderr)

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
            print(f"[DEBUG] Visiting parent: {parent}", file=sys.stderr)

        try:
            for project in list_child_projects(projects_client, parent):
                if project.project_id and project.project_id not in seen_projects:
                    seen_projects.add(project.project_id)
                    discovered_projects.append(project.project_id)
                    if debug:
                        print(f"[DEBUG] project: {project.project_id} (parent={parent})", file=sys.stderr)
        except Exception as e:
            print(f"[WARN] Cannot list projects under {parent}: {e}", file=sys.stderr)

        try:
            for folder in list_child_folders(folders_client, parent):
                folder_name = folder.name
                if folder_name in excluded_folders:
                    if debug:
                        print(f"[DEBUG] skip excluded folder subtree: {folder_name}", file=sys.stderr)
                    continue
                queue.append(folder_name)
        except Exception as e:
            print(f"[WARN] Cannot list folders under {parent}: {e}", file=sys.stderr)

    discovered_projects.sort()
    return discovered_projects


def extract_status_code(err: Exception) -> Optional[int]:
    code = getattr(err, "code", None)

    if isinstance(code, int):
        return code

    if callable(code):
        try:
            v = code()
            if isinstance(v, int):
                return v
            if hasattr(v, "value"):
                return int(v.value)
        except Exception:
            pass

    response = getattr(err, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code

    return None


def is_retryable_error(err: Exception) -> bool:
    if isinstance(
        err,
        (
            gexc.TooManyRequests,
            gexc.InternalServerError,
            gexc.BadGateway,
            gexc.ServiceUnavailable,
            gexc.GatewayTimeout,
            gexc.DeadlineExceeded,
        ),
    ):
        return True

    status = extract_status_code(err)
    if status in RETRYABLE_STATUS:
        return True

    text = str(err).lower()
    if status == 403 and ("quota" in text or "rate limit" in text):
        return True
    if "user rate limit exceeded" in text or "quota exceeded" in text:
        return True

    return False


def call_with_backoff(fn, *, max_retries: int, initial_delay: float, max_delay: float):
    delay = initial_delay
    last_err = None

    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if not is_retryable_error(e) or attempt == max_retries:
                raise

        sleep_for = random.uniform(0, delay)
        time.sleep(sleep_for)
        delay = min(max_delay, delay * 2)

    raise last_err  # type: ignore


def compute_firewalls_client() -> compute_v1.FirewallsClient:
    return compute_v1.FirewallsClient()


def iter_firewalls_for_project(
    client: compute_v1.FirewallsClient,
    project_id: str,
    *,
    max_retries: int,
    initial_delay: float,
    max_delay: float,
    timeout: int,
) -> Iterable[compute_v1.Firewall]:
    # The official Compute client supports retry and timeout parameters.
    # We disable built-in retry here and keep your existing custom backoff logic.
    pager = call_with_backoff(
        lambda: client.list(
            project=project_id,
            retry=None,
            timeout=timeout,
        ),
        max_retries=max_retries,
        initial_delay=initial_delay,
        max_delay=max_delay,
    )

    for rule in pager:
        yield rule


def normalize_rule(project_id: str, rule: compute_v1.Firewall) -> Dict[str, str]:
    def to_list(value) -> List[str]:
        if value is None:
            return []
        try:
            return [str(x) for x in value]
        except TypeError:
            return [str(value)]

    def join_list(value) -> str:
        return ",".join(to_list(value))

    def fmt_ports(entries) -> str:
        parts = []
        if not entries:
            return ""

        for entry in entries:
            proto = str(getattr(entry, "ip_protocol", "") or "")
            ports = getattr(entry, "ports", None)
            if ports:
                parts.append(f"{proto}:{'/'.join(str(p) for p in ports)}")
            else:
                parts.append(proto)
        return ";".join(parts)

    log_config = getattr(rule, "log_config", None)

    return {
        "project_id": project_id,
        "name": str(getattr(rule, "name", "") or ""),
        "id": str(getattr(rule, "id", "") or ""),
        "network": str(getattr(rule, "network", "") or ""),
        "direction": str(getattr(rule, "direction", "") or ""),
        "priority": str(getattr(rule, "priority", "") or ""),
        "disabled": str(getattr(rule, "disabled", "") or ""),
        "sourceRanges": join_list(getattr(rule, "source_ranges", None)),
        "destinationRanges": join_list(getattr(rule, "destination_ranges", None)),
        "sourceTags": join_list(getattr(rule, "source_tags", None)),
        "targetTags": join_list(getattr(rule, "target_tags", None)),
        "sourceServiceAccounts": join_list(getattr(rule, "source_service_accounts", None)),
        "targetServiceAccounts": join_list(getattr(rule, "target_service_accounts", None)),
        "allowed": fmt_ports(getattr(rule, "allowed", None)),
        "denied": fmt_ports(getattr(rule, "denied", None)),
        "logConfig_enable": str(getattr(log_config, "enable", "") if log_config else ""),
        "description": str(getattr(rule, "description", "") or ""),
        "creationTimestamp": str(getattr(rule, "creation_timestamp", "") or ""),
        "selfLink": str(getattr(rule, "self_link", "") or ""),
    }


def fetch_project_rules(
    project_id: str,
    *,
    max_retries: int,
    initial_delay: float,
    max_delay: float,
    timeout: int,
) -> Tuple[str, List[Dict[str, str]], Optional[str]]:
    client = compute_firewalls_client()
    rows: List[Dict[str, str]] = []

    try:
        start = time.time()
        for rule in iter_firewalls_for_project(
            client,
            project_id,
            max_retries=max_retries,
            initial_delay=initial_delay,
            max_delay=max_delay,
            timeout=timeout,
        ):
            rows.append(normalize_rule(project_id, rule))
            if timeout and (time.time() - start) > timeout:
                return project_id, rows, f"Timeout after {timeout}s (partial results)"

        return project_id, rows, None

    except Exception as e:
        status = extract_status_code(e)
        return project_id, rows, f"{type(e).__name__} status={status} error={str(e)[:500]}"


def main():
    ap = argparse.ArgumentParser(
        description="List GCP VPC firewall rules across all projects in a GCP organization and export to CSV."
    )
    ap.add_argument("--org-id", required=True, help="Organization ID")
    ap.add_argument("--exclude-folder", action="append", default=[], help="Folder ID to exclude, repeatable")
    ap.add_argument("--csv-out", default="../csvs/list_firewall.csv")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Number of concurrent workers.")
    ap.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help="Max retries on quota/5xx.")
    ap.add_argument("--initial-delay", type=float, default=DEFAULT_INITIAL_DELAY, help="Initial backoff delay (s).")
    ap.add_argument("--max-delay", type=float, default=DEFAULT_MAX_DELAY, help="Max backoff delay (s).")
    ap.add_argument("--per-project-timeout", type=int, default=DEFAULT_TIMEOUT, help="Seconds before timing out a project listing (0 disables).")
    ap.add_argument("--errors-out", default=None, help="Optional path to write a CSV of project errors.")
    ap.add_argument("--debug", action="store_true", help="Enable verbose discovery logs")
    args = ap.parse_args()

    if args.workers < 1:
        print("[error] --workers must be >= 1", file=sys.stderr)
        sys.exit(2)

    projects = list_active_projects_in_org(
        org_id=args.org_id,
        exclude_folder_ids=args.exclude_folder,
        debug=args.debug,
    )
    if not projects:
        print(f"No projects found in organization {args.org_id}.", file=sys.stderr)
        sys.exit(2)

    print(f"[INFO] Loaded {len(projects)} projects from organization {args.org_id}", file=sys.stderr)
    if args.exclude_folder:
        print(f"[INFO] Excluding folder subtree(s): {', '.join(args.exclude_folder)}", file=sys.stderr)
    print(f"[INFO] Parallel workers: {args.workers}", file=sys.stderr)

    fieldnames = [
        "project_id", "name", "id", "network", "direction", "priority", "disabled",
        "sourceRanges", "destinationRanges", "sourceTags", "targetTags",
        "sourceServiceAccounts", "targetServiceAccounts",
        "allowed", "denied", "logConfig_enable", "description",
        "creationTimestamp", "selfLink"
    ]

    errors: List[Dict[str, str]] = []

    with open(args.csv_out, "w", newline="", encoding="utf-8") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=fieldnames)
        writer.writeheader()

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [
                ex.submit(
                    fetch_project_rules,
                    pid,
                    max_retries=args.max_retries,
                    initial_delay=args.initial_delay,
                    max_delay=args.max_delay,
                    timeout=args.per_project_timeout,
                )
                for pid in projects
            ]

            done = 0
            total = len(futures)

            for fut in as_completed(futures):
                project_id, rows, err = fut.result()

                for r in rows:
                    writer.writerow(r)

                if err:
                    errors.append({"project_id": project_id, "error": err})

                done += 1
                print(f"[INFO] ({done}/{total}) Project: {project_id} | Rules found: {len(rows)}", file=sys.stderr)

    if args.errors_out:
        with open(args.errors_out, "w", newline="", encoding="utf-8") as f_err:
            w = csv.DictWriter(f_err, fieldnames=["project_id", "error"])
            w.writeheader()
            for e in errors:
                w.writerow(e)

    if errors:
        print(f"Completed with {len(errors)} project(s) having errors.", file=sys.stderr)
        print("Tip: check permissions (compute.firewalls.list) and whether Compute API is enabled.", file=sys.stderr)
        sys.exit(1)

    print("Completed successfully.", file=sys.stderr)


if __name__ == "__main__":
    main()