#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import google.auth
from google.auth.transport.requests import AuthorizedSession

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

USER_PRINCIPAL_RE = re.compile(r"^user:(.+)$")
GROUP_PRINCIPAL_RE = re.compile(r"^group:(.+)$")
DOMAIN_PRINCIPAL_RE = re.compile(r"^domain:(.+)$")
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


def format_primary_scope(scope_kind: str, scope_value: str) -> str:
    if scope_kind == "project":
        return scope_value if str(scope_value).startswith("projects/") else f"projects/{scope_value}"
    if scope_kind == "folder":
        return scope_value if str(scope_value).startswith("folders/") else f"folders/{scope_value}"
    if scope_kind == "organization":
        return scope_value if str(scope_value).startswith("organizations/") else f"organizations/{scope_value}"
    return scope_value


class GCPClient:
    def __init__(self, user_agent="principal-iam-audit/1.0", max_retries=6, backoff_initial=1.0, backoff_max=32.0, verbose=False):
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
    def __init__(self, client: GCPClient, scope: str, excluded_folders: Set[str], verbose: bool):
        self.client = client
        self.scope = normalize_scope(scope)
        self.excluded_folders = {normalize_folder(f) for f in excluded_folders}
        self.verbose = verbose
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
                    if SERVICE_ACCOUNT_PRINCIPAL_RE.match(member) or DELETED_SERVICE_ACCOUNT_PRINCIPAL_RE.match(member):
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

    def scope_key_for_record(self, rec: BindingRecord) -> Tuple[str, str]:
        if rec.project:
            return "project", rec.project
        if rec.folders:
            return "folder", rec.folders[0]
        if rec.organization:
            return "organization", rec.organization
        return "unknown", ""

    def evaluate_binding(self, rec: BindingRecord) -> None:
        if USER_PRINCIPAL_RE.match(rec.principal):
            rec.recommendations.add("IAM-R4")
        if rec.principal in {"allUsers", "allAuthenticatedUsers"} or DOMAIN_PRINCIPAL_RE.match(rec.principal):
            rec.recommendations.add("IAM-R6")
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
                    r.recommendations.add("IAM-R12")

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

    def run(self) -> List[Dict[str, str]]:
        bindings = self.fetch_bindings()
        self.log(f"Fetched {len(bindings)} non-SA IAM bindings after folder exclusions")

        grouped: Dict[Tuple[str, str, str], List[BindingRecord]] = defaultdict(list)
        for rec in bindings:
            self.evaluate_binding(rec)
            scope_kind, scope_value = self.scope_key_for_record(rec)
            grouped[(scope_kind, scope_value, rec.principal)].append(rec)

        self.apply_cross_scope_checks(grouped)

        rows: List[Dict[str, str]] = []
        for (scope_kind, scope_value, principal), recs in grouped.items():
            all_recs = sorted({x for r in recs for x in r.recommendations})
            if not all_recs:
                continue

            role_entries = sorted({
                self.format_role_entry_for_scope(r, scope_kind, scope_value)
                for r in recs
                if self.format_role_entry_for_scope(r, scope_kind, scope_value)
            })

            rows.append({
                "folder/projetct/org": format_primary_scope(scope_kind, scope_value),
                "principal": principal,
                "roles et permissions (sur quel le folder/projet/org ou une resouce specifique dans le projet)": " && ".join(role_entries),
                "Recommendation to verify": ", ".join(all_recs),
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
    p = argparse.ArgumentParser(description="Audit IAM for users, groups, domains, allUsers, allAuthenticatedUsers")
    p.add_argument("--org-id", required=True, help="Numeric organization ID, without organizations/ prefix")
    p.add_argument("--exclude-folder", action="append", default=[])
    p.add_argument("--csv-out", default="../csvs/list_principals.csv")
    p.add_argument("--json-out", default="principal_iam_audit.json")
    p.add_argument("--max-retries", type=int, default=6)
    p.add_argument("--backoff-initial", type=float, default=1.0)
    p.add_argument("--backoff-max", type=float, default=32.0)
    p.add_argument("--verbose", action="store_true")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()
    client = GCPClient(max_retries=args.max_retries, backoff_initial=args.backoff_initial, backoff_max=args.backoff_max, verbose=args.verbose)
    scope = f"organizations/{str(args.org_id).strip().replace('organizations/', '')}"
    auditor = Auditor(client, scope, set(args.exclude_folder), args.verbose)
    rows = auditor.run()
    write_csv(rows, args.csv_out)
    write_json(rows, args.json_out)
    print(f"Done. Findings: {len(rows)}")
    print(f"CSV : {args.csv_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
