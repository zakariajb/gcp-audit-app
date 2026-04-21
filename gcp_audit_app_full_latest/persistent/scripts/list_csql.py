#!/usr/bin/env python3
import argparse
import csv
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Set

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from google.cloud import resourcemanager_v3


CSV_HEADER = [
    "project_id","instance_name","connection_name","region","database_version","state","tier",
    "network_mode","private_network","ipv4_enabled","public_ips","private_ips","authorized_networks",
    "require_ssl","psc_enabled",
    "backup_enabled","backup_start_time","backup_location","backup_retention","pitr_enabled",
    "transaction_log_retention_days",
    "enabled_flags",
    "availability_type","is_replica","replica_source","replica_names","replica_count","failover_replica_name",
    "disk_type","disk_size_gb","disk_autoresize","disk_autoresize_limit_gb","data_cache_enabled",
    "cmek_kms_key_name",
    "maintenance_day","maintenance_hour","maintenance_update_track",
    "insights_enabled","insights_query_string_length","insights_record_application_tags","insights_record_client_address",
    "db_audit_enabled","sql_server_audit_enabled",
    "service_account_email","labels",
]

_tls = threading.local()
_print_lock = threading.Lock()

RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def eprint(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def get_service():
    if not hasattr(_tls, "svc"):
        _tls.svc = build("sqladmin", "v1beta4", cache_discovery=False)
    return _tls.svc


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


def execute_with_retries(
    request,
    max_attempts=8,
    base_delay=1.0,
    max_delay=60.0,
):
    attempt = 0

    while True:
        try:
            return request.execute()

        except HttpError as e:
            status = int(getattr(e.resp, "status", 0))

            if status not in RETRYABLE_STATUSES:
                raise

            attempt += 1
            if attempt >= max_attempts:
                raise

            retry_after = None
            try:
                retry_after = int(e.resp.get("retry-after"))
            except Exception:
                pass

            if retry_after is not None:
                sleep_time = retry_after
            else:
                exp = min(max_delay, base_delay * (2 ** attempt))
                jitter = random.uniform(0.5, 1.5)
                sleep_time = exp * jitter

            time.sleep(sleep_time)


def labels_str(d: dict | None) -> str:
    if not d:
        return ""
    return ";".join([f"{k}={v}" for k, v in sorted(d.items())])


def flags_str(flags: list | None) -> str:
    if not flags:
        return ""
    out = []
    for f in flags:
        if not f:
            continue
        n = f.get("name")
        if not n:
            continue
        v = f.get("value", "")
        out.append(f"{n}={v}")
    return ";".join(out)


def ips_by_type(ip_addresses: list | None):
    public_ips, private_ips = [], []
    if not ip_addresses:
        return public_ips, private_ips
    for ip in ip_addresses:
        if not ip:
            continue
        typ = ip.get("type", "")
        addr = ip.get("ipAddress", "")
        if not addr:
            continue
        if typ in ("PRIVATE",):
            private_ips.append(addr)
        else:
            public_ips.append(addr)
    public_ips = list(dict.fromkeys(public_ips))
    private_ips = list(dict.fromkeys(private_ips))
    return public_ips, private_ips


def network_mode(private_ips, public_ips):
    has_priv = bool(private_ips)
    has_pub = bool(public_ips)
    if has_priv and has_pub:
        return "BOTH"
    if has_priv and not has_pub:
        return "PRIVATE_ONLY"
    if has_pub and not has_priv:
        return "PUBLIC_ONLY"
    return "NONE"


def authorized_networks_str(auth_nets: list | None) -> str:
    if not auth_nets:
        return ""
    cidrs = [n.get("value", "") for n in auth_nets if n and n.get("value")]
    cidrs = list(dict.fromkeys(cidrs))
    return ",".join(cidrs)


def backup_retention_str(backup_cfg: dict) -> str:
    br = (backup_cfg.get("backupRetentionSettings") or {})
    retained = br.get("retainedBackups", "")
    unit = br.get("retentionUnit", "")
    if retained == "" and unit == "":
        return ""
    return f"{retained}_{unit}".strip("_")


def list_project(project_id: str):
    svc = get_service()
    rows = []
    req = svc.instances().list(project=project_id)

    try:
        while req:
            resp = execute_with_retries(req)

            for inst in resp.get("items", []):
                settings = inst.get("settings", {}) or {}
                ip_cfg = settings.get("ipConfiguration", {}) or {}
                backup_cfg = settings.get("backupConfiguration", {}) or {}
                mw = settings.get("maintenanceWindow", {}) or {}
                insights = settings.get("insightsConfig", {}) or {}

                public_ips, private_ips = ips_by_type(inst.get("ipAddresses"))
                nmode = network_mode(private_ips, public_ips)

                psc_cfg = ip_cfg.get("pscConfig") or ip_cfg.get("privateServiceConnect") or {}
                psc_enabled = ""
                if isinstance(psc_cfg, dict) and "pscEnabled" in psc_cfg:
                    psc_enabled = psc_cfg.get("pscEnabled")

                pitr_enabled = backup_cfg.get("pointInTimeRecoveryEnabled", "")
                txn_log_retention_days = backup_cfg.get("transactionLogRetentionDays", "")

                replica_cfg = inst.get("replicaConfiguration") or {}
                is_replica = bool(replica_cfg)
                replica_source = replica_cfg.get("masterInstanceName", "") if isinstance(replica_cfg, dict) else ""
                replica_names = inst.get("replicaNames") or []
                if not isinstance(replica_names, list):
                    replica_names = []

                db_audit = settings.get("databaseAuditConfig") or {}
                sql_server_audit = settings.get("sqlServerAuditConfig") or {}
                db_audit_enabled = db_audit.get("enabled", "") if isinstance(db_audit, dict) else ""
                sql_server_audit_enabled = sql_server_audit.get("enabled", "") if isinstance(sql_server_audit, dict) else ""

                labels = settings.get("userLabels") or inst.get("labels") or {}

                row = {
                    "project_id": project_id,
                    "instance_name": inst.get("name", ""),
                    "connection_name": inst.get("connectionName", ""),
                    "region": inst.get("region", ""),
                    "database_version": inst.get("databaseVersion", ""),
                    "state": inst.get("state", ""),
                    "tier": settings.get("tier", ""),
                    "network_mode": nmode,
                    "private_network": ip_cfg.get("privateNetwork", ""),
                    "ipv4_enabled": ip_cfg.get("ipv4Enabled", ""),
                    "public_ips": ",".join(public_ips),
                    "private_ips": ",".join(private_ips),
                    "authorized_networks": authorized_networks_str(ip_cfg.get("authorizedNetworks")),
                    "require_ssl": ip_cfg.get("requireSsl", ""),
                    "psc_enabled": psc_enabled,
                    "backup_enabled": backup_cfg.get("enabled", ""),
                    "backup_start_time": backup_cfg.get("startTime", ""),
                    "backup_location": backup_cfg.get("location", "") or backup_cfg.get("backupLocation", ""),
                    "backup_retention": backup_retention_str(backup_cfg),
                    "pitr_enabled": pitr_enabled,
                    "transaction_log_retention_days": txn_log_retention_days,
                    "enabled_flags": flags_str(settings.get("databaseFlags")),
                    "availability_type": settings.get("availabilityType", ""),
                    "is_replica": is_replica,
                    "replica_source": replica_source,
                    "replica_names": ",".join(replica_names),
                    "replica_count": len(replica_names),
                    "failover_replica_name": (inst.get("failoverReplica") or {}).get("name", ""),
                    "disk_type": settings.get("dataDiskType", ""),
                    "disk_size_gb": settings.get("dataDiskSizeGb", ""),
                    "disk_autoresize": settings.get("storageAutoResize", ""),
                    "disk_autoresize_limit_gb": settings.get("storageAutoResizeLimit", ""),
                    "data_cache_enabled": (settings.get("dataCacheConfig") or {}).get("dataCacheEnabled", ""),
                    "cmek_kms_key_name": (settings.get("diskEncryptionConfiguration") or {}).get("kmsKeyName", ""),
                    "maintenance_day": mw.get("day", ""),
                    "maintenance_hour": mw.get("hour", ""),
                    "maintenance_update_track": mw.get("updateTrack", ""),
                    "insights_enabled": insights.get("queryInsightsEnabled", ""),
                    "insights_query_string_length": insights.get("queryStringLength", ""),
                    "insights_record_application_tags": insights.get("recordApplicationTags", ""),
                    "insights_record_client_address": insights.get("recordClientAddress", ""),
                    "db_audit_enabled": db_audit_enabled,
                    "sql_server_audit_enabled": sql_server_audit_enabled,
                    "service_account_email": inst.get("serviceAccountEmailAddress", "") or inst.get("serviceAccountEmail", ""),
                    "labels": labels_str(labels),
                }

                rows.append([row.get(h, "") for h in CSV_HEADER])

            req = svc.instances().list_next(req, resp)

        return rows, None

    except HttpError as e:
        status = getattr(e.resp, "status", "NA")
        return rows, f"{project_id}: HTTP_{status} {e}"
    except Exception as e:
        return rows, f"{project_id}: ERROR {type(e).__name__} {e}"


def main():
    ap = argparse.ArgumentParser(description="Cloud SQL inventory across all projects in a GCP organization -> CSV")
    ap.add_argument("--org-id", required=True, help="Organization ID")
    ap.add_argument("--exclude-folder", action="append", default=[], help="Folder ID to exclude, repeatable")
    ap.add_argument("--csv-out", default="../csvs/list_csql.csv")
    ap.add_argument("--errors", default="errors_cloudsql.log", help="Errors log file")
    ap.add_argument("--workers", type=int, default=12, help="Threads (default 12)")
    ap.add_argument("--debug", action="store_true", help="Enable verbose discovery logs")
    args = ap.parse_args()

    if args.workers < 1:
        raise SystemExit("--workers must be >= 1")

    projects = list_active_projects_in_org(
        org_id=args.org_id,
        exclude_folder_ids=args.exclude_folder,
        debug=args.debug,
    )
    if not projects:
        raise SystemExit(f"No projects found in organization {args.org_id}.")

    eprint(f"[INFO] Loaded {len(projects)} projects from organization {args.org_id}")
    if args.exclude_folder:
        eprint(f"[INFO] Excluding folder subtree(s): {', '.join(args.exclude_folder)}")
    eprint(f"[INFO] Parallel workers: {args.workers}")

    lock = threading.Lock()
    total = len(projects)
    done = 0

    with open(args.csv_out, "w", newline="", encoding="utf-8") as fcsv, \
         open(args.errors, "w", encoding="utf-8") as ferr:
        w = csv.writer(fcsv)
        w.writerow(CSV_HEADER)

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(list_project, p): p for p in projects}

            for fut in as_completed(futures):
                project_id = futures[fut]
                rows, err = fut.result()
                with lock:
                    if rows:
                        w.writerows(rows)
                    if err:
                        ferr.write(err + "\n")
                    done += 1
                    eprint(f"[INFO] ({done}/{total}) Project: {project_id} | Instances found: {len(rows)}")

    print(f"Done. CSV: {args.csv_out} | Errors: {args.errors}")


if __name__ == "__main__":
    main()