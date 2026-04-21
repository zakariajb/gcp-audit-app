#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import random
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterable, List, Optional, Set

import google.auth
from google.auth.transport.requests import AuthorizedSession

CAI_URL = "https://cloudasset.googleapis.com/v1/{scope}:searchAllIamPolicies"
DEFAULT_TIMEOUT = 60
MAX_PAGE_SIZE = 500


def normalize_folder(folder: Optional[str]) -> Optional[str]:
    if not folder:
        return None
    folder = folder.strip()
    if folder.startswith("folders/"):
        return folder
    return f"folders/{folder}"


def backoff_sleep(attempt: int, base: float = 1.0, cap: float = 32.0) -> None:
    delay = min(cap, base * (2 ** attempt))
    time.sleep(random.uniform(0, delay))


def is_retryable_status(status_code: int) -> bool:
    return status_code in {408, 429, 500, 502, 503, 504}


def request_with_backoff(
    session: AuthorizedSession,
    method: str,
    url: str,
    *,
    params: Optional[dict] = None,
    timeout: int = DEFAULT_TIMEOUT,
    max_attempts: int = 8,
):
    last_error = None
    for attempt in range(max_attempts):
        try:
            resp = session.request(method, url, params=params, timeout=timeout)

            if is_retryable_status(resp.status_code):
                last_error = RuntimeError(
                    f"Retryable HTTP {resp.status_code}: {resp.text[:500]}"
                )
                backoff_sleep(attempt)
                continue

            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:2000]}")

            return resp.json()

        except Exception as exc:
            last_error = exc
            if attempt == max_attempts - 1:
                break
            backoff_sleep(attempt)

    raise RuntimeError(f"Request failed after {max_attempts} attempts: {last_error}")


def build_role_string(binding: dict) -> str:
    role = binding.get("role", "")
    condition = binding.get("condition")
    if condition:
        title = condition.get("title")
        expression = condition.get("expression")
        if title:
            return f"{role}[condition:{title}]"
        if expression:
            return f"{role}[condition]"
    return role


def should_exclude_result(result: dict, excluded_folder: Optional[str]) -> bool:
    if not excluded_folder:
        return False

    resource = (result.get("resource") or "").strip()
    folders = set(result.get("folders") or [])

    if excluded_folder in folders:
        return True

    if resource == excluded_folder or resource.endswith(f"/{excluded_folder}"):
        return True

    return False


def iter_principals(binding: dict) -> Iterable[str]:
    for member in binding.get("members", []) or []:
        if member.startswith("user:") or member.startswith("group:"):
            yield member


def process_page(
    results: List[dict],
    excluded_folder: Optional[str],
) -> Dict[str, Dict[str, Set[str]]]:
    """
    Returns:
        {
          principal: {
            resource1: {role1, role2},
            resource2: {role3}
          }
        }
    """
    local_map: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))

    for result in results:
        if should_exclude_result(result, excluded_folder):
            continue

        resource = result.get("resource", "")
        policy = result.get("policy") or {}
        bindings = policy.get("bindings") or []

        for binding in bindings:
            role_str = build_role_string(binding)
            if not role_str:
                continue

            for principal in iter_principals(binding):
                local_map[principal][resource].add(role_str)

    return local_map


def merge_maps(
    target: Dict[str, Dict[str, Set[str]]],
    incoming: Dict[str, Dict[str, Set[str]]],
) -> None:
    for principal, resource_map in incoming.items():
        for resource, roles in resource_map.items():
            target[principal][resource].update(roles)


def fetch_and_process(
    session: AuthorizedSession,
    org_id: str,
    excluded_folder: Optional[str],
    page_size: int,
    workers: int,
    timeout: int,
) -> Dict[str, Dict[str, Set[str]]]:
    scope = f"organizations/{org_id}"
    url = CAI_URL.format(scope=scope)

    aggregate: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    futures = []

    with ThreadPoolExecutor(max_workers=workers) as executor:
        next_page_token = None

        while True:
            params = {"pageSize": min(page_size, MAX_PAGE_SIZE)}
            if next_page_token:
                params["pageToken"] = next_page_token

            payload = request_with_backoff(
                session,
                "GET",
                url,
                params=params,
                timeout=timeout,
            )

            results = payload.get("results", []) or []
            if results:
                futures.append(executor.submit(process_page, results, excluded_folder))

            next_page_token = payload.get("nextPageToken")
            if not next_page_token:
                break

        for fut in futures:
            merge_maps(aggregate, fut.result())

    return aggregate

def write_csv(
    output_file: str,
    aggregate: Dict[str, Dict[str, Set[str]]],
) -> None:
    with open(output_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["principal"])

        for principal in sorted(aggregate.keys()):
            writer.writerow([principal])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export GCP IAM users/groups from an organization to CSV."
    )
    parser.add_argument("--org-id", required=True, help="Numeric GCP organization ID")
    parser.add_argument("--csv-out", default="../csvs/list_users_unique.csv", help="Output CSV file path")
    parser.add_argument(
        "--exclude-folder",
        default=None,
        help="Folder to exclude, e.g. 456789012345 or folders/456789012345",
    )
    parser.add_argument("--workers", type=int, default=16, help="Number of worker threads")
    parser.add_argument("--page-size", type=int, default=500, help="Cloud Asset page size, max 500")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    excluded_folder = normalize_folder(args.exclude_folder)

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    session = AuthorizedSession(credentials)

    try:
        aggregate = fetch_and_process(
            session=session,
            org_id=args.org_id,
            excluded_folder=excluded_folder,
            page_size=args.page_size,
            workers=args.workers,
            timeout=args.timeout,
        )

        write_csv(args.csv_out, aggregate)
        print(f"Done. Wrote {len(aggregate)} unique principals to {args.csv_out}", file=sys.stderr)
        return 0

    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())