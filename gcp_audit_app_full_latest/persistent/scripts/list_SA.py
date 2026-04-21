#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import google.auth
from google.auth.transport.requests import AuthorizedSession

RFC3339_MAX_YEAR = 9999
BASIC_ROLES = {"roles/owner", "roles/editor", "roles/viewer"}
SA_USER_ROLE = "roles/iam.serviceAccountUser"
SA_TOKEN_CREATOR_ROLE = "roles/iam.serviceAccountTokenCreator"
SA_ADMIN_ROLE = "roles/iam.serviceAccountAdmin"
RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}

HIGH_RISK_ROLE_PATTERNS = [
    re.compile(r"(^|/)owner$"),
    re.compile(r"(^|/)editor$"),
    re.compile(r"(^|/).*(admin|administrator)$"),
    re.compile(r"^roles/resourcemanager\.projectIamAdmin$"),
    re.compile(r"^roles/iam\.serviceAccount(Admin|KeyAdmin|TokenCreator|User)$"),
    re.compile(r"^roles/iam\.roleAdmin$"),
]
WRITE_ROLE_HINTS = (".admin", "Admin", "editor", "Editor", ".write", ".update")

DEFAULT_OR_SERVICE_AGENT_PATTERNS = [
    re.compile(r".+-compute@developer\.gserviceaccount\.com$"),
    re.compile(r".+@appspot\.gserviceaccount\.com$"),
    re.compile(r"service-\d+@.+\.iam\.gserviceaccount\.com$"),
    re.compile(r"service-\d+@gcp-[^.]+\.iam\.gserviceaccount\.com$"),
]

SERVICE_ACCOUNT_PRINCIPAL_RE = re.compile(r"^serviceAccount:(.+)$")
DELETED_SERVICE_ACCOUNT_PRINCIPAL_RE = re.compile(r"^deleted:serviceAccount:(.+?)(?:\?uid=.*)?$")


@dataclass
class BindingRecord:
    principal: str
    role: str
    resource: str
    asset_type: str
    project: str
    folders: Tuple[str, ...]
    organization: str
    recommendations: Set[str] = field(default_factory=set)


@dataclass
class ServiceAccountKeyInfo:
    name: str
    key_type: str
    key_origin: str
    valid_after: Optional[str]
    valid_before: Optional[str]
    disabled: Optional[bool]

    @property
    def short_name(self) -> str:
        return self.name.split("/")[-1]


@dataclass
class ServiceAccountInfo:
    email: str
    project_id: Optional[str]
    display_name: Optional[str]
    disabled: Optional[bool]
    keys: List[ServiceAccountKeyInfo]
    exists: bool = True
    is_user_managed_sa: bool = True


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_rfc3339(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)
    except Exception:
        return None


def normalize_scope(scope: str) -> str:
    scope = scope.strip().strip("/")
    if scope.startswith(("organizations/", "folders/", "projects/")):
        return scope
    raise ValueError("scope must be organizations/..., folders/..., or projects/...")


def normalize_folder(folder: str) -> str:
    folder = folder.strip().strip("/")
    if folder.isdigit():
        return f"folders/{folder}"
    if folder.startswith("folders/") and folder.split("/")[-1].isdigit():
        return folder
    raise ValueError(f"invalid folder identifier: {folder}")


def extract_service_account_email(principal: str) -> Optional[str]:
    m = SERVICE_ACCOUNT_PRINCIPAL_RE.match(principal)
    if m:
        return m.group(1)
    m = DELETED_SERVICE_ACCOUNT_PRINCIPAL_RE.match(principal)
    return m.group(1) if m else None


def infer_project_id_from_sa_email(sa_email: str) -> Optional[str]:
    if sa_email.endswith(".iam.gserviceaccount.com"):
        _, _, domain = sa_email.partition("@")
        if domain.endswith(".iam.gserviceaccount.com"):
            project_id = domain.replace(".iam.gserviceaccount.com", "")
            if project_id and project_id != "developer":
                return project_id
    return None


def is_user_managed_service_account_email(sa_email: str) -> bool:
    return not any(p.match(sa_email) for p in DEFAULT_OR_SERVICE_AGENT_PATTERNS)


def format_primary_scope(scope_kind: str, scope_value: str) -> str:
    if scope_kind == "project":
        return scope_value if str(scope_value).startswith("projects/") else f"projects/{scope_value}"
    if scope_kind == "folder":
        return scope_value if str(scope_value).startswith("folders/") else f"folders/{scope_value}"
    if scope_kind == "organization":
        return scope_value if str(scope_value).startswith("organizations/") else f"organizations/{scope_value}"
    return scope_value


class GCPClient:
    def __init__(self, user_agent="sa-iam-audit/1.0", max_retries=6, backoff_initial=1.0, backoff_max=32.0, verbose=False):
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        self.session = AuthorizedSession(creds)
        self.session.headers.update({"User-Agent": user_agent})
        self.max_retries = max_retries
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.verbose = verbose

    def _request(self, method: str, url: str, **kwargs):
        attempt = 0
        while True:
            try:
                resp = self.session.request(method, url, timeout=60, **kwargs)
            except Exception as e:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                sleep_s = random.uniform(0, min(self.backoff_max, self.backoff_initial * (2 ** (attempt - 1))))
                if self.verbose:
                    print(f"[backoff] request error {type(e).__name__}: sleeping {sleep_s:.2f}s for {url}", file=sys.stderr)
                time.sleep(sleep_s)
                continue

            if resp.status_code in RETRYABLE_HTTP_CODES:
                attempt += 1
                if attempt > self.max_retries:
                    raise RuntimeError(f"{method} {url} failed [{resp.status_code}]: {resp.text[:500]}")
                retry_after = resp.headers.get("Retry-After")
                if retry_after and str(retry_after).isdigit():
                    sleep_s = min(self.backoff_max, float(retry_after))
                else:
                    sleep_s = random.uniform(0, min(self.backoff_max, self.backoff_initial * (2 ** (attempt - 1))))
                if self.verbose:
                    print(f"[backoff] HTTP {resp.status_code}: sleeping {sleep_s:.2f}s for {url}", file=sys.stderr)
                time.sleep(float(sleep_s))
                continue

            if resp.status_code >= 400:
                raise RuntimeError(f"{method} {url} failed [{resp.status_code}]: {resp.text[:500]}")
            return resp

    def get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        resp = self._request("GET", url, params=params)
        return resp.json() if resp.text else {}

    def paginate_get(self, url: str, params: Optional[Dict[str, Any]] = None, item_field: str = "results") -> Iterable[Dict[str, Any]]:
        params = dict(params or {})
        while True:
            data = self.get(url, params=params)
            for item in data.get(item_field, []) or []:
                yield item
            token = data.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token


class Auditor:
    def __init__(self, client: GCPClient, scope: str, excluded_folders: Set[str], workers: int, key_max_age_days: int, verbose: bool, include_all_service_accounts: bool):
        self.client = client
        self.scope = normalize_scope(scope)
        self.excluded_folders = {normalize_folder(f) for f in excluded_folders}
        self.workers = workers
        self.key_max_age_days = key_max_age_days
        self.verbose = verbose
        self.include_all_service_accounts = include_all_service_accounts
        self._project_number_to_id: Dict[str, str] = {}

    def log(self, msg: str) -> None:
        if self.verbose:
            print(msg, file=sys.stderr)

    def resolve_project_id(self, project_ref: str) -> str:
        if not project_ref:
            return ""
        project_ref = str(project_ref).strip()
        if project_ref.startswith("projects/"):
            project_ref = project_ref.split("/", 1)[1]
        if not project_ref:
            return ""
        if not project_ref.isdigit():
            return project_ref
        cached = self._project_number_to_id.get(project_ref)
        if cached:
            return cached
        for url in (
            f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_ref}",
            f"https://cloudresourcemanager.googleapis.com/v3/projects/{project_ref}",
        ):
            try:
                data = self.client.get(url)
                project_id = data.get("projectId") or data.get("project_id") or ""
                if project_id:
                    self._project_number_to_id[project_ref] = project_id
                    return project_id
            except Exception:
                pass
        self._project_number_to_id[project_ref] = project_ref
        return project_ref

    def fetch_bindings(self) -> List[BindingRecord]:
        url = f"https://cloudasset.googleapis.com/v1/{self.scope}:searchAllIamPolicies"
        params = {"pageSize": 500}
        records: List[BindingRecord] = []
        for result in self.client.paginate_get(url, params=params, item_field="results"):
            folders = tuple(result.get("folders", []) or [])
            if self.excluded_folders.intersection(folders):
                continue
            policy = result.get("policy", {}) or {}
            for binding in policy.get("bindings", []) or []:
                role = binding.get("role", "")
                for member in binding.get("members", []) or []:
                    if not extract_service_account_email(member):
                        continue
                    records.append(
                        BindingRecord(
                            principal=member,
                            role=role,
                            resource=result.get("resource", "") or "",
                            asset_type=result.get("assetType", "") or "",
                            project=self.resolve_project_id(result.get("project", "") or ""),
                            folders=folders,
                            organization=result.get("organization", "") or "",
                        )
                    )
        return records

    def discover_projects_in_scope(self, bindings: List[BindingRecord]) -> List[str]:
        projects: Set[str] = {b.project for b in bindings if b.project}
        if self.scope.startswith("projects/"):
            projects.add(self.scope.split("/", 1)[1])
        return sorted(projects)

    def list_service_accounts_in_project(self, project_id: str) -> List[str]:
        service_accounts: List[str] = []
        url = "https://iam.googleapis.com/v1/projects/-/serviceAccounts"
        params: Dict[str, Any] = {"pageSize": 100, "name": f"projects/{project_id}"}
        while True:
            data = self.client.get(url, params=params)
            for sa in data.get("accounts", []) or []:
                email = sa.get("email")
                if email and is_user_managed_service_account_email(email):
                    service_accounts.append(email)
            token = data.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        return service_accounts

    def discover_service_accounts(self, projects: List[str]) -> Dict[str, str]:
        discovered: Dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=min(self.workers, max(1, len(projects)))) as pool:
            futs = {pool.submit(self.list_service_accounts_in_project, pid): pid for pid in projects}
            for fut in as_completed(futs):
                pid = futs[fut]
                try:
                    for email in fut.result():
                        discovered[email] = pid
                except Exception as e:
                    self.log(f"[warn] SA discovery failed for project {pid}: {e}")
        return discovered

    def scope_key_for_record(self, rec: BindingRecord) -> Tuple[str, str]:
        if rec.project:
            return "project", rec.project
        if rec.folders:
            return "folder", rec.folders[0]
        if rec.organization:
            return "organization", rec.organization
        return "unknown", ""

    def evaluate_binding(self, rec: BindingRecord) -> None:
        if rec.role in BASIC_ROLES:
            rec.recommendations.add("IAM-R8")
        scope_kind, _ = self.scope_key_for_record(rec)
        if rec.role in {SA_USER_ROLE, SA_TOKEN_CREATOR_ROLE} and scope_kind in {"project", "folder"}:
            rec.recommendations.add("IAM-R7")
        if self.is_high_risk_role(rec.role) or self.looks_like_write_role(rec.role):
            rec.recommendations.add("IAM-R9")

    def apply_cross_scope_checks(self, grouped: Dict[Tuple[str, str, str], List[BindingRecord]]) -> None:
        for recs in grouped.values():
            roles = {r.role for r in recs}
            if SA_USER_ROLE in roles and SA_ADMIN_ROLE in roles:
                for r in recs:
                    r.recommendations.add("IAM-R24")

    def build_sa_project_candidates(self, grouped: Dict[Tuple[str, str, str], List[BindingRecord]], discovered_sa_to_project: Dict[str, str]) -> Dict[str, List[str]]:
        candidates: Dict[str, Set[str]] = defaultdict(set)
        for (scope_kind, scope_value, principal), recs in grouped.items():
            sa_email = extract_service_account_email(principal)
            if not sa_email:
                continue
            inferred = infer_project_id_from_sa_email(sa_email)
            if inferred:
                candidates[sa_email].add(inferred)
            if scope_kind == "project" and scope_value:
                candidates[sa_email].add(scope_value.split("/", 1)[1] if str(scope_value).startswith("projects/") else scope_value)
            for r in recs:
                if r.project:
                    candidates[sa_email].add(r.project.split("/", 1)[1] if str(r.project).startswith("projects/") else r.project)
        for sa_email, pid in discovered_sa_to_project.items():
            candidates[sa_email].add(pid)
            inferred = infer_project_id_from_sa_email(sa_email)
            if inferred:
                candidates[sa_email].add(inferred)
        return {k: sorted(v) for k, v in candidates.items()}

    def load_service_accounts(self, sa_projects: Dict[str, List[str]]) -> Dict[str, ServiceAccountInfo]:
        results: Dict[str, ServiceAccountInfo] = {}
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = {pool.submit(self.fetch_service_account_info, sa, projects): sa for sa, projects in sa_projects.items()}
            for fut in as_completed(futs):
                sa = futs[fut]
                try:
                    results[sa] = fut.result()
                except Exception as e:
                    self.log(f"[warn] SA lookup failed for {sa}: {e}")
        return results

    def fetch_service_account_info(self, sa_email: str, project_candidates: List[str]) -> ServiceAccountInfo:
        inferred_project = infer_project_id_from_sa_email(sa_email)
        seen: Set[str] = set()
        candidates: List[str] = []
        for pid in project_candidates + ([inferred_project] if inferred_project else []):
            if pid and pid not in seen:
                seen.add(pid)
                candidates.append(f"projects/{pid}/serviceAccounts/{sa_email}")
        candidates.append(f"projects/-/serviceAccounts/{sa_email}")

        keys: List[ServiceAccountKeyInfo] = []
        last_error = None
        for candidate in candidates:
            try:
                data = self.client.get(
                    f"https://iam.googleapis.com/v1/{candidate}/keys",
                    params={"keyTypes": "USER_MANAGED"},
                )
                for k in data.get("keys", []) or []:
                    if k.get("keyType") != "USER_MANAGED":
                        continue
                    keys.append(
                        ServiceAccountKeyInfo(
                            name=k.get("name", ""),
                            key_type=k.get("keyType", ""),
                            key_origin=k.get("keyOrigin", ""),
                            valid_after=k.get("validAfterTime"),
                            valid_before=k.get("validBeforeTime"),
                            disabled=k.get("disabled"),
                        )
                    )
                break
            except Exception as e:
                last_error = e
        if self.verbose and not keys and last_error:
            self.log(f"[debug] Key lookup failed for {sa_email}: {last_error}")

        return ServiceAccountInfo(
            email=sa_email,
            project_id=inferred_project or next((p for p in project_candidates if p), None),
            display_name=None,
            disabled=None,
            keys=keys,
            exists=True,
            is_user_managed_sa=True,
        )

    def apply_service_account_checks(self, sa_info: ServiceAccountInfo, records: List[BindingRecord]) -> None:
        user_keys = [k for k in sa_info.keys if k.key_type == "USER_MANAGED"]
        has_excessive_role = any(self.is_high_risk_role(r.role) or self.looks_like_write_role(r.role) for r in records if r.role)

        if has_excessive_role:
            for r in records:
                r.recommendations.add("IAM-R14")
        if user_keys:
            for r in records:
                r.recommendations.add("IAM-R16")
        if user_keys and has_excessive_role:
            for r in records:
                r.recommendations.add("IAM-R15")

        now = utcnow()
        max_age_seconds = self.key_max_age_days * 86400
        has_old_user_key = False
        has_no_meaningful_expiry = False
        for k in user_keys:
            created = parse_rfc3339(k.valid_after)
            expires = parse_rfc3339(k.valid_before)
            if created and (now - created).total_seconds() > max_age_seconds:
                has_old_user_key = True
            if not expires or expires.year >= RFC3339_MAX_YEAR:
                has_no_meaningful_expiry = True

        if has_old_user_key:
            for r in records:
                r.recommendations.add("IAM-R22")
        if has_no_meaningful_expiry and user_keys:
            for r in records:
                r.recommendations.add("IAM-R27")

    def is_high_risk_role(self, role: str) -> bool:
        if role in BASIC_ROLES:
            return True
        if role.startswith(("organizations/", "projects/")):
            lowered = role.lower()
            return any(x in lowered for x in ["admin", "owner", "editor", "security", "iam"])
        return any(p.search(role) for p in HIGH_RISK_ROLE_PATTERNS)

    def looks_like_write_role(self, role: str) -> bool:
        return any(h in role for h in WRITE_ROLE_HINTS)

    def format_role_entry_for_scope(self, rec: BindingRecord, scope_kind: str, scope_value: str) -> str:
        role_name = rec.role.split("/")[-1] if "/" in rec.role else rec.role
        if not role_name:
            return ""
        main_scope = format_primary_scope(scope_kind, scope_value)
        resource = (rec.resource or "").strip()
        if not resource:
            return role_name
        if resource == main_scope:
            return role_name
        if scope_kind == "project":
            if resource in {scope_value, f"projects/{scope_value}"} or resource.endswith(f"/projects/{scope_value}"):
                return role_name
        elif scope_kind in {"folder", "organization"} and resource == scope_value:
            return role_name
        return f"{role_name} on {resource}"

    def add_synthetic_service_account_rows(self, grouped: Dict[Tuple[str, str, str], List[BindingRecord]], sa_info_map: Dict[str, ServiceAccountInfo]) -> None:
        for sa_email, sa_info in sa_info_map.items():
            project_id = sa_info.project_id or infer_project_id_from_sa_email(sa_email)
            if not project_id:
                continue
            key = ("project", project_id, f"serviceAccount:{sa_email}")
            if key in grouped:
                continue
            grouped[key].append(
                BindingRecord(
                    principal=f"serviceAccount:{sa_email}",
                    role="",
                    resource=f"projects/{project_id}/serviceAccounts/{sa_email}",
                    asset_type="iam.googleapis.com/ServiceAccount",
                    project=project_id,
                    folders=tuple(),
                    organization="",
                )
            )

    def run(self) -> List[Dict[str, str]]:
        bindings = self.fetch_bindings()
        self.log(f"Fetched {len(bindings)} SA IAM bindings after folder exclusions")

        grouped: Dict[Tuple[str, str, str], List[BindingRecord]] = defaultdict(list)
        for rec in bindings:
            self.evaluate_binding(rec)
            scope_kind, scope_value = self.scope_key_for_record(rec)
            grouped[(scope_kind, scope_value, rec.principal)].append(rec)

        projects = self.discover_projects_in_scope(bindings)
        discovered_sa_to_project = self.discover_service_accounts(projects)
        sa_projects = self.build_sa_project_candidates(grouped, discovered_sa_to_project)
        sa_info_map = self.load_service_accounts(sa_projects)

        if self.include_all_service_accounts:
            self.add_synthetic_service_account_rows(grouped, sa_info_map)

        rows: List[Dict[str, str]] = []
        for (scope_kind, scope_value, principal), recs in grouped.items():
            sa_email = extract_service_account_email(principal)
            if not sa_email:
                continue
            if sa_email in sa_info_map:
                self.apply_service_account_checks(sa_info_map[sa_email], recs)

            all_recs = sorted({x for r in recs for x in r.recommendations})
            include_row = bool(all_recs) or self.include_all_service_accounts
            if not include_row:
                continue

            role_entries = sorted({
                self.format_role_entry_for_scope(r, scope_kind, scope_value)
                for r in recs
                if self.format_role_entry_for_scope(r, scope_kind, scope_value)
            })
            key_cols = [""] * 5
            if sa_email in sa_info_map:
                keys = sorted(
                    [k for k in sa_info_map[sa_email].keys if k.key_type == "USER_MANAGED"],
                    key=lambda k: (k.valid_after or "", k.short_name),
                )
                for idx, key in enumerate(keys[:5]):
                    key_cols[idx] = f"{key.short_name} - {key.valid_before or 'no-expiry'}"

            rows.append({
                "folder/projetct/org": format_primary_scope(scope_kind, scope_value),
                "principal": principal,
                "roles et permissions (sur quel le folder/projet/org ou une resouce specifique dans le projet)": " && ".join(role_entries),
                "clé 1": key_cols[0],
                "clé 2": key_cols[1],
                "clé 3": key_cols[2],
                "clé 4": key_cols[3],
                "clé 5": key_cols[4],
                "Recommendation to verify": ", ".join(all_recs) if all_recs else "",
            })

        rows.sort(key=lambda r: (
            r["folder/projetct/org"],
            r["principal"],
            r["Recommendation to verify"],
            r["roles et permissions (sur quel le folder/projet/org ou une resouce specifique dans le projet)"],
        ))
        return rows


def write_csv(rows: List[Dict[str, str]], output_path: str) -> None:
    headers = [
        "folder/projetct/org",
        "principal",
        "roles et permissions (sur quel le folder/projet/org ou une resouce specifique dans le projet)",
        "clé 1", "clé 2", "clé 3", "clé 4", "clé 5",
        "Recommendation to verify",
    ]
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=headers,
            delimiter=",",
            quotechar='"',
            quoting=csv.QUOTE_MINIMAL,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Audit IAM for user-managed service accounts and keys")
    p.add_argument("--org-id", required=True, help="Numeric organization ID, without organizations/ prefix")
    p.add_argument("--exclude-folder", action="append", default=[])
    p.add_argument("--workers", type=int, default=max(8, min(32, (os.cpu_count() or 4) * 4)))
    p.add_argument("--key-max-age-days", type=int, default=90)
    p.add_argument("--csv-out", default="../csvs/list_SA.csv")
    p.add_argument("--json-out", default="sa_iam_audit.json")
    p.add_argument("--max-retries", type=int, default=6)
    p.add_argument("--backoff-initial", type=float, default=1.0)
    p.add_argument("--backoff-max", type=float, default=32.0)
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--include-all-service-accounts", action="store_true")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()
    client = GCPClient(max_retries=args.max_retries, backoff_initial=args.backoff_initial, backoff_max=args.backoff_max, verbose=args.verbose)
    scope = f"organizations/{str(args.org_id).strip().replace('organizations/', '')}"
    auditor = Auditor(client, scope, set(args.exclude_folder), args.workers, args.key_max_age_days, args.verbose, args.include_all_service_accounts)
    rows = auditor.run()
    write_csv(rows, args.csv_out)
    print(f"Done. Findings: {len(rows)}")
    print(f"CSV : {args.csv_out}")
    print(f"JSON: {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
