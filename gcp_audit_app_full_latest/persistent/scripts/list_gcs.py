#!/usr/bin/env python3
"""
Fast audit of Google Cloud Storage buckets against selected recommendations.

This corrected version favors fast discovery methods that are reliable at scale:
- Cloud Resource Manager REST API for folder/project hierarchy discovery
- Cloud Storage JSON API buckets.list per project for bucket discovery
- Cloud Storage JSON API getIamPolicy per bucket for public access checks

Why this approach
-----------------
Cloud Asset Inventory can be very fast, but org-scope search results can vary depending on
permissions and API behavior in some environments. For correctness and predictability, this
script uses Resource Manager for scoping and Cloud Storage's native buckets.list method for
bucket enumeration. buckets.list is the authoritative API for listing buckets in a project.

Output
------
- CSV with one row per bucket
- Columns: bucket, project, location, and one status column per recommendation

Supported recommendations
-------------------------
- DS-R55 : Ensure Cloud Storage buckets have Uniform Bucket-Level Access Enabled
- DS-R56 : Ensure that there are no publicly accessible storage buckets/objects that contain restricted or sensitive data.
- DS-R59 : Configure GCS Data Lifecycle Policy
- DS-R60 : Review locations of where data is stored
- DS-R61 : Ensures object versioning is enabled on storage buckets
- DS-R62 : Implement GCS Bucket Locks for Compliance or legal hold
- DS-R64 : Enable storage bucket logging on public buckets

Notes
-----
- DS-R56 cannot be proven perfectly without inspecting every object ACL when UBLA is disabled.
  In that case, if no public access is found at the bucket/default-object-acl/IAM level, the script
  returns MANUAL_REVIEW.
- DS-R60 needs an allow-list to become an automatic COMPLIANT/NON_COMPLIANT decision.
  Without --allowed-locations and/or --allowed-location-types, it returns MANUAL_REVIEW.
- DS-R62 is treated as COMPLIANT when either a retention policy is locked or default event-based hold
  is enabled. This is a pragmatic bucket-level approximation.

Authentication
--------------
The script retrieves an OAuth access token using, in order:
    1. Application Default Credentials
    2. Compute Engine / Vertex AI metadata server
    3. gcloud auth print-access-token

Required API permissions
------------------------
- Resource Manager: folders.list, projects.list
- Cloud Storage JSON API: storage.buckets.list, storage.buckets.get, storage.buckets.getIamPolicy

Examples
--------
python3 gcp_bucket_recommendations_audit.py --org-id 123456789012
python3 gcp_bucket_recommendations_audit.py --org-id 123456789012 --exclude-folders 456789012345
python3 gcp_bucket_recommendations_audit.py --org-id 123456789012 --max-workers 16 --output-prefix buckets_audit.csv
python3 gcp_bucket_recommendations_audit.py --org-id 123456789012 --allowed-locations EU EUROPE-WEST1 --allowed-location-types multi-region region
python3 gcp_bucket_recommendations_audit.py --org-id 123456789012 --projects p1 p2 p3
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

PUBLIC_MEMBERS = {"allUsers", "allAuthenticatedUsers"}
CSV_COLUMNS = [
    "project_id",
    "project_number",
    "bucket_name",
    "bucket_url",
    "location",
    "location_type",
    "storage_class",
    "ds_r55_ubla_enabled",
    "ds_r56_no_public_access",
    "ds_r59_lifecycle_policy",
    "ds_r60_location_review",
    "ds_r61_versioning_enabled",
    "ds_r62_bucket_lock_or_legal_hold",
    "ds_r64_logging_on_public_buckets",
    "notes",
]


class AuditError(RuntimeError):
    pass


class GoogleApiClient:
    def __init__(self, http_timeout_sec: int = 60) -> None:
        self.http_timeout_sec = max(10, int(http_timeout_sec))
        self._token: Optional[str] = None
        self._token_lock = threading.Lock()

    def _get_access_token_from_adc(self) -> Optional[str]:
        try:
            import google.auth
            from google.auth.transport.requests import Request
        except Exception:
            return None

        try:
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            credentials.refresh(Request())
            token = getattr(credentials, "token", None)
            if token:
                return str(token)
        except Exception:
            return None
        return None

    def _get_access_token_from_metadata(self) -> Optional[str]:
        req = urllib.request.Request(
            url="http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                payload = json.loads(raw) if raw else {}
                token = payload.get("access_token")
                if token:
                    return str(token)
        except Exception:
            return None
        return None

    def _get_access_token_from_gcloud(self) -> Optional[str]:
        try:
            proc = subprocess.run(
                ["gcloud", "auth", "print-access-token"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError:
            return None
        except Exception:
            return None

        if proc.returncode != 0:
            return None

        token = (proc.stdout or "").strip()
        return token or None

    def _get_access_token(self) -> str:
        with self._token_lock:
            if self._token:
                return self._token

            token = self._get_access_token_from_adc()
            if not token:
                token = self._get_access_token_from_metadata()
            if not token:
                token = self._get_access_token_from_gcloud()

            if not token:
                raise AuditError(
                    "Failed to obtain access token from ADC, metadata server, or gcloud auth print-access-token"
                )

            self._token = token
            return token

    def _request_json(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        allow_404: bool = False,
        retry_on_401: bool = True,
    ) -> Any:
        full_url = url
        if params:
            qs = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None and v != ""},
                doseq=True,
            )
            full_url = f"{url}?{qs}"

        payload = None
        headers = {
            "Authorization": f"Bearer {self._get_access_token()}",
            "Accept": "application/json",
        }
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url=full_url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout_sec) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry_on_401:
                with self._token_lock:
                    self._token = None
                return self._request_json(
                    method,
                    url,
                    params=params,
                    body=body,
                    allow_404=allow_404,
                    retry_on_401=False,
                )
            if exc.code == 404 and allow_404:
                return None
            try:
                err_body = exc.read().decode("utf-8")
            except Exception:
                err_body = ""
            raise AuditError(f"HTTP {exc.code} for {full_url}: {err_body[:800]}")
        except urllib.error.URLError as exc:
            raise AuditError(f"Request failed for {full_url}: {exc}")

    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None, allow_404: bool = False) -> Any:
        return self._request_json("GET", url, params=params, allow_404=allow_404)


class BucketAuditor:
    def __init__(
        self,
        org_id: str,
        projects: Optional[List[str]] = None,
        exclude_folders: Optional[List[str]] = None,
        allowed_locations: Optional[List[str]] = None,
        allowed_location_types: Optional[List[str]] = None,
        csv_out: str = "gcp_bucket_audit.csv",
        max_workers: int = 16,
        http_timeout_sec: int = 60,
        quiet: bool = False,
    ) -> None:
        self.org_id = str(org_id)
        self.explicit_projects = set(projects or [])
        self.exclude_folders = {str(x) for x in (exclude_folders or [])}
        self.allowed_locations = {x.upper() for x in (allowed_locations or [])}
        self.allowed_location_types = {x.lower() for x in (allowed_location_types or [])}
        self.csv_out = csv_out
        self.max_workers = max(1, int(max_workers))
        self.quiet = quiet
        self.api = GoogleApiClient(http_timeout_sec=http_timeout_sec)
        self._log_lock = threading.Lock()

    def log(self, message: str) -> None:
        if self.quiet:
            return
        with self._log_lock:
            print(message, flush=True)

    def paged_get(self, url: str, list_field: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        params = dict(params or {})
        items: List[Dict[str, Any]] = []
        while True:
            payload = self.api.get_json(url, params=params) or {}
            items.extend(payload.get(list_field) or [])
            token = payload.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        return items

    # ---------- Resource Manager discovery ----------
    def list_folders(self, parent: str) -> List[Dict[str, Any]]:
        return self.paged_get(
            "https://cloudresourcemanager.googleapis.com/v3/folders",
            "folders",
            params={"parent": parent, "pageSize": 1000},
        )

    def list_projects_under_parent(self, parent: str) -> List[Dict[str, Any]]:
        return self.paged_get(
            "https://cloudresourcemanager.googleapis.com/v3/projects",
            "projects",
            params={"parent": parent, "pageSize": 1000},
        )

    def collect_descendant_folders(self, root_folder_id: str) -> Set[str]:
        seen: Set[str] = set()
        stack = [str(root_folder_id)]
        while stack:
            folder_id = stack.pop()
            if folder_id in seen:
                continue
            seen.add(folder_id)
            for child in self.list_folders(f"folders/{folder_id}"):
                child_name = str(child.get("name") or "")
                child_id = child_name.split("/")[-1] if "/" in child_name else ""
                if child_id and child_id not in seen:
                    stack.append(child_id)
        return seen

    def discover_projects(self) -> List[Dict[str, Any]]:
        effective_excluded: Set[str] = set()
        for folder_id in self.exclude_folders:
            effective_excluded.add(folder_id)
            effective_excluded.update(self.collect_descendant_folders(folder_id))

        if self.explicit_projects:
            projects: List[Dict[str, Any]] = []
            for project_id in sorted(self.explicit_projects):
                p = self.api.get_json(f"https://cloudresourcemanager.googleapis.com/v3/projects/{project_id}") or {}
                parent = p.get("parent") or ""
                parent_folder_id = ""
                if isinstance(parent, str) and parent.startswith("folders/"):
                    parent_folder_id = parent.split("/")[-1]
                elif isinstance(parent, dict):
                    parent_folder_id = str(parent.get("name") or "").split("/")[-1]
                if parent_folder_id and parent_folder_id in effective_excluded:
                    self.log(f"[skip] project {project_id} under excluded folder {parent_folder_id}")
                    continue
                if str(p.get("state") or "") == "DELETE_REQUESTED":
                    continue
                projects.append(p)
            return sorted(projects, key=lambda x: str(x.get("projectId") or ""))

        discovered: List[Dict[str, Any]] = []
        stack = [f"organizations/{self.org_id}"]
        while stack:
            parent = stack.pop()
            for project in self.list_projects_under_parent(parent):
                if str(project.get("state") or "") == "DELETE_REQUESTED":
                    continue
                discovered.append(project)
            for folder in self.list_folders(parent):
                folder_name = str(folder.get("name") or "")
                folder_id = folder_name.split("/")[-1] if "/" in folder_name else ""
                if not folder_id:
                    continue
                if folder_id in effective_excluded:
                    self.log(f"[skip] excluded folder {folder_id}")
                    continue
                stack.append(folder_name)

        return sorted(discovered, key=lambda x: str(x.get("projectId") or ""))

    # ---------- Fast bucket discovery via Cloud Storage buckets.list ----------
    def list_buckets_for_project(self, project_ref: str) -> List[Dict[str, Any]]:
        """
        project_ref can be projectId or projectNumber. The Cloud Storage JSON API accepts a project identifier.
        projection=full is used so bucket ACL/defaultObjectAcl and other metadata are returned where authorized.
        """
        params: Dict[str, Any] = {
            "project": project_ref,
            "projection": "full",
            "maxResults": 1000,
        }
        items: List[Dict[str, Any]] = []
        while True:
            payload = self.api.get_json("https://storage.googleapis.com/storage/v1/b", params=params) or {}
            items.extend(payload.get("items") or [])
            token = payload.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        return items

    def discover_buckets(self, projects: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        out: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        total = len(projects)
        completed = 0
        with ThreadPoolExecutor(max_workers=min(self.max_workers, max(1, total))) as executor:
            future_map = {}
            for proj in projects:
                project_id = str(proj.get("projectId") or "")
                project_number = str(proj.get("projectNumber") or "")
                project_ref = project_number or project_id
                future_map[executor.submit(self.list_buckets_for_project, project_ref)] = proj

            for future in as_completed(future_map):
                completed += 1
                proj = future_map[future]
                project_id = str(proj.get("projectId") or "")
                try:
                    buckets = future.result()
                    self.log(f"[projects {completed}/{total}] {project_id}: {len(buckets)} buckets")
                    for bucket in buckets:
                        out.append((proj, bucket))
                except Exception as exc:
                    self.log(f"[projects {completed}/{total}] {project_id}: bucket listing failed: {exc}")
        return out

    # ---------- Bucket evaluation ----------
    def get_bucket_iam_policy(self, bucket_name: str) -> Dict[str, Any]:
        url = f"https://storage.googleapis.com/storage/v1/b/{urllib.parse.quote(bucket_name, safe='')}/iam"
        return self.api.get_json(url, params={"optionsRequestedPolicyVersion": 3}, allow_404=True) or {}

    def detect_public_access(self, bucket_meta: Dict[str, Any], iam_policy: Dict[str, Any]) -> Tuple[bool, List[str], bool]:
        reasons: List[str] = []
        for binding in (iam_policy.get("bindings") or []):
            role = str(binding.get("role") or "")
            for member in (binding.get("members") or []):
                if member in PUBLIC_MEMBERS:
                    reasons.append(f"IAM:{member}:{role}")

        for acl_field in ("acl", "defaultObjectAcl"):
            for acl in (bucket_meta.get(acl_field) or []):
                entity = str(acl.get("entity") or "")
                if entity in PUBLIC_MEMBERS:
                    reasons.append(f"{acl_field}:{entity}:{acl.get('role')}")

        ubla_enabled = bool((((bucket_meta.get("iamConfiguration") or {}).get("uniformBucketLevelAccess") or {}).get("enabled")))
        object_level_unknown = not ubla_enabled
        return bool(reasons), reasons, object_level_unknown

    def evaluate_bucket(self, project: Dict[str, Any], bucket_meta: Dict[str, Any]) -> Dict[str, str]:
        project_id = str(project.get("projectId") or "")
        project_number = str(project.get("projectNumber") or "")
        bucket_name = str(bucket_meta.get("name") or "")

        row: Dict[str, str] = {col: "" for col in CSV_COLUMNS}
        row["project_id"] = project_id
        row["project_number"] = project_number
        row["bucket_name"] = bucket_name
        row["bucket_url"] = f"gs://{bucket_name}"

        location = str(bucket_meta.get("location") or "")
        location_type = str(bucket_meta.get("locationType") or "")
        storage_class = str(bucket_meta.get("storageClass") or "")
        row["location"] = location
        row["location_type"] = location_type
        row["storage_class"] = storage_class

        try:
            iam = self.get_bucket_iam_policy(bucket_name)
            iam_error = ""
        except Exception as exc:
            iam = {}
            iam_error = str(exc)

        iam_cfg = bucket_meta.get("iamConfiguration") or {}
        ubla_enabled = bool(((iam_cfg.get("uniformBucketLevelAccess") or {}).get("enabled")))
        pap_mode = str(iam_cfg.get("publicAccessPrevention") or "")
        versioning_enabled = bool((bucket_meta.get("versioning") or {}).get("enabled"))
        lifecycle_rules = (bucket_meta.get("lifecycle") or {}).get("rule") or []
        logging_cfg = bucket_meta.get("logging") or {}
        retention_policy = bucket_meta.get("retentionPolicy") or {}
        retention_locked = bool(retention_policy.get("isLocked"))
        default_event_based_hold = bool(bucket_meta.get("defaultEventBasedHold"))

        is_public, public_reasons, object_acl_unknown = self.detect_public_access(bucket_meta, iam)

        notes: List[str] = []
        if iam_error:
            notes.append(f"IAM policy read issue: {iam_error}")
        if pap_mode:
            notes.append(f"PAP={pap_mode}")
        if public_reasons:
            notes.append("public=" + ";".join(public_reasons))

        row["ds_r55_ubla_enabled"] = "COMPLIANT" if ubla_enabled else "NON_COMPLIANT"

        if pap_mode.lower() == "enforced":
            row["ds_r56_no_public_access"] = "COMPLIANT"
        elif is_public:
            row["ds_r56_no_public_access"] = "NON_COMPLIANT"
        elif object_acl_unknown:
            row["ds_r56_no_public_access"] = "MANUAL_REVIEW"
            notes.append("UBLA disabled: per-object ACLs may still expose objects")
        else:
            row["ds_r56_no_public_access"] = "COMPLIANT"

        row["ds_r59_lifecycle_policy"] = "COMPLIANT" if lifecycle_rules else "NON_COMPLIANT"

        if not self.allowed_locations and not self.allowed_location_types:
            row["ds_r60_location_review"] = "MANUAL_REVIEW"
            notes.append("No allowed location policy supplied to script")
        else:
            location_ok = (not self.allowed_locations) or (location.upper() in self.allowed_locations)
            location_type_ok = (not self.allowed_location_types) or (location_type.lower() in self.allowed_location_types)
            row["ds_r60_location_review"] = "COMPLIANT" if (location_ok and location_type_ok) else "NON_COMPLIANT"

        row["ds_r61_versioning_enabled"] = "COMPLIANT" if versioning_enabled else "NON_COMPLIANT"

        row["ds_r62_bucket_lock_or_legal_hold"] = "COMPLIANT" if (retention_locked or default_event_based_hold) else "NON_COMPLIANT"
        if retention_locked:
            notes.append("retentionPolicy.isLocked=true")
        if default_event_based_hold:
            notes.append("defaultEventBasedHold=true")

        if is_public:
            has_logging = bool(logging_cfg.get("logBucket"))
            row["ds_r64_logging_on_public_buckets"] = "COMPLIANT" if has_logging else "NON_COMPLIANT"
            if has_logging:
                notes.append(f"logging={logging_cfg.get('logBucket')}/{logging_cfg.get('logObjectPrefix', '')}")
        else:
            row["ds_r64_logging_on_public_buckets"] = "NOT_APPLICABLE"

        row["notes"] = " | ".join(notes)
        return row

    def write_csv(self, rows: List[Dict[str, str]]) -> None:
        with open(self.csv_out, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)

    def run(self) -> str:
        self.log("Discovering projects with Resource Manager API...")
        projects = self.discover_projects()
        self.log(f"Projects in scope: {len(projects)}")

        self.log("Discovering buckets with Cloud Storage JSON API buckets.list...")
        bucket_targets = self.discover_buckets(projects)
        self.log(f"Buckets in scope: {len(bucket_targets)}")

        if not bucket_targets:
            self.write_csv([])
            self.log(f"No buckets found. Empty CSV written to {self.csv_out}")
            return self.csv_out

        rows: List[Dict[str, str]] = []
        total = len(bucket_targets)
        completed = 0
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_map = {
                executor.submit(self.evaluate_bucket, project, bucket_meta): (project, bucket_meta)
                for project, bucket_meta in bucket_targets
            }
            for future in as_completed(future_map):
                completed += 1
                project, bucket_meta = future_map[future]
                project_id = str(project.get("projectId") or "")
                bucket_name = str(bucket_meta.get("name") or "")
                try:
                    rows.append(future.result())
                    self.log(f"[buckets {completed}/{total}] {project_id}:{bucket_name}")
                except Exception as exc:
                    self.log(f"[buckets {completed}/{total}] {project_id}:{bucket_name} ERROR {exc}")
                    rows.append({
                        "project_id": project_id,
                        "project_number": str(project.get("projectNumber") or ""),
                        "bucket_name": bucket_name,
                        "bucket_url": f"gs://{bucket_name}",
                        "location": str(bucket_meta.get("location") or ""),
                        "location_type": str(bucket_meta.get("locationType") or ""),
                        "storage_class": str(bucket_meta.get("storageClass") or ""),
                        "ds_r55_ubla_enabled": "ERROR",
                        "ds_r56_no_public_access": "ERROR",
                        "ds_r59_lifecycle_policy": "ERROR",
                        "ds_r60_location_review": "ERROR",
                        "ds_r61_versioning_enabled": "ERROR",
                        "ds_r62_bucket_lock_or_legal_hold": "ERROR",
                        "ds_r64_logging_on_public_buckets": "ERROR",
                        "notes": str(exc),
                    })

        rows.sort(key=lambda r: (r["project_id"], r["bucket_name"]))
        self.write_csv(rows)
        self.log(f"CSV written: {self.csv_out} ({len(rows)} bucket rows)")
        return self.csv_out


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit GCS buckets and export one CSV row per bucket")
    parser.add_argument("--org-id", required=True, help="Google Cloud organization ID")
    parser.add_argument("--projects", nargs="*", help="Optional explicit list of project IDs")
    parser.add_argument("--exclude-folders", nargs="*", default=[], help="Folder IDs to exclude, including descendants")
    parser.add_argument("--allowed-locations", nargs="*", default=[], help="Allowed bucket locations for DS-R60, e.g. EU EUROPE-WEST1")
    parser.add_argument("--allowed-location-types", nargs="*", default=[], help="Allowed location types for DS-R60, e.g. region dual-region multi-region")
    parser.add_argument("--csv-out", default="../csvs/list_gcs.csv", help="Output CSV path")
    parser.add_argument("--max-workers", type=int, default=16, help="Parallel worker count")
    parser.add_argument("--http-timeout-sec", type=int, default=60, help="Timeout per HTTP call")
    parser.add_argument("--quiet", action="store_true", help="Reduce console output")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    auditor = BucketAuditor(
        org_id=args.org_id,
        projects=args.projects,
        exclude_folders=args.exclude_folders,
        allowed_locations=args.allowed_locations,
        allowed_location_types=args.allowed_location_types,
        csv_out=args.csv_out,
        max_workers=args.max_workers,
        http_timeout_sec=args.http_timeout_sec,
        quiet=args.quiet,
    )
    auditor.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())