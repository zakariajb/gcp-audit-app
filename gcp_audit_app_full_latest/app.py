import csv
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

import markdown
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"

SCRIPTS_DIR = Path(os.getenv("SCRIPTS_DIR", "/persistent/scripts")).resolve()
CSVS_DIR = Path(os.getenv("CSVS_DIR", "/persistent/csvs")).resolve()
OPTIONS_DIR = Path(os.getenv("OPTIONS_DIR", "/persistent/options")).resolve()

SCRIPT_TIMEOUT_SECONDS = int(os.getenv("SCRIPT_TIMEOUT_SECONDS", "300"))
CSV_PREVIEW_MAX_ROWS = int(os.getenv("CSV_PREVIEW_MAX_ROWS", "200"))

for p in (SCRIPTS_DIR, CSVS_DIR, OPTIONS_DIR):
    p.mkdir(parents=True, exist_ok=True)

DEFAULT_OPTIONS_PATH = OPTIONS_DIR / "default_options.json"
RESOURCE_LABELS_PATH = OPTIONS_DIR / "resource_labels.json"
EXECUTION_LOG_PATH = OPTIONS_DIR / "execution.log"
README_PATH = SCRIPTS_DIR / "README.md"

DEFAULT_RESOURCE_LABELS = {
    "list_clusters": "GKE Clusters",
    "list_csql": "Cloud SQL Instances",
    "list_dns": "Cloud DNS Zones",
    "list_firewall": "Firewall Rules",
    "list_gcs": "Cloud Storage Buckets",
    "list_nats": "Cloud NAT Gateways",
    "list_principals": "IAM Principals",
    "list_SA": "Service Accounts",
    "list_users": "Users",
    "list_vms": "Virtual Machines",
}
DEFAULT_OPTIONS = {"org_id": "", "exclude_folders": []}

if not DEFAULT_OPTIONS_PATH.exists():
    DEFAULT_OPTIONS_PATH.write_text(json.dumps(DEFAULT_OPTIONS, indent=2), encoding="utf-8")
if not RESOURCE_LABELS_PATH.exists():
    RESOURCE_LABELS_PATH.write_text(json.dumps(DEFAULT_RESOURCE_LABELS, indent=2), encoding="utf-8")

app = FastAPI(title="GCP Resource Audit")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
run_lock = Lock()

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

def log_line(message: str) -> None:
    line = f"[{utc_now()}] {message}"
    print(line, file=sys.stdout, flush=True)
    with EXECUTION_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")

def log_block(title: str, content: str | bytes | None) -> None:
    if content is None:
        return
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    if not content:
        return
    log_line(title)
    for raw_line in str(content).splitlines():
        line = raw_line.rstrip()
        if line:
            log_line(f"  {line}")

def read_json(path: Path, fallback: Any) -> Any:
    try:
        if not path.exists():
            return fallback
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log_line(f"Failed to read {path.name}: {type(exc).__name__}: {exc}")
        return fallback

def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")

def get_default_options() -> dict[str, Any]:
    data = read_json(DEFAULT_OPTIONS_PATH, DEFAULT_OPTIONS)
    if not isinstance(data, dict):
        return dict(DEFAULT_OPTIONS)
    return {
        "org_id": str(data.get("org_id", "") or ""),
        "exclude_folders": [str(x).strip() for x in data.get("exclude_folders", []) if str(x).strip()],
    }

def get_resource_labels() -> dict[str, str]:
    data = read_json(RESOURCE_LABELS_PATH, DEFAULT_RESOURCE_LABELS)
    if not isinstance(data, dict):
        return dict(DEFAULT_RESOURCE_LABELS)
    return {str(k): str(v) for k, v in data.items()}

def sanitize_script_filename(name: str) -> str:
    clean = name.strip()
    if not clean.endswith(".py"):
        clean += ".py"
    if "/" in clean or "\\" in clean:
        raise ValueError("Script name must not contain path separators.")
    if not re.fullmatch(r"[A-Za-z0-9_]+\.py", clean):
        raise ValueError("Script name must contain only letters, digits, and underscores, and end with .py")
    return clean

def list_script_files() -> list[Path]:
    return sorted(
        [p for p in SCRIPTS_DIR.glob("*.py") if p.is_file() and not p.name.startswith("_")],
        key=lambda p: p.name.lower(),
    )

def stem_to_label(stem: str, labels: dict[str, str]) -> str:
    if stem in labels and labels[stem].strip():
        return labels[stem].strip()
    human = stem.replace("_", " ").replace("-", " ").strip()
    return " ".join(
        word.upper() if word.lower() in {"gcp", "gke", "iam", "dns", "sql", "nat"} else word.capitalize()
        for word in human.split()
    )

def csv_for_script(script_name: str) -> Path:
    return CSVS_DIR / f"{Path(script_name).stem}.csv"

def parse_custom_options(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid custom options: {exc}")

def merge_options(defaults: dict[str, Any], custom_tokens: list[str]) -> list[str]:
    has_org_override = "--org-id" in custom_tokens
    has_exclude_override = "--exclude-folder" in custom_tokens
    final_args: list[str] = []
    if defaults.get("org_id") and not has_org_override:
        final_args.extend(["--org-id", str(defaults["org_id"])])
    if defaults.get("exclude_folders") and not has_exclude_override:
        for folder in defaults["exclude_folders"]:
            final_args.extend(["--exclude-folder", str(folder)])
    final_args.extend(custom_tokens)
    return final_args

def csv_preview(path: Path, max_rows: int = CSV_PREVIEW_MAX_ROWS) -> dict[str, Any]:
    if not path.exists():
        return {
            "exists": False,
            "headers": [],
            "rows": [],
            "total_rows": 0,
            "preview_rows": 0,
            "preview_limit": max_rows,
        }

    rows: list[list[str]] = []
    headers: list[str] = []
    total_rows = 0

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        try:
            headers = next(reader)
        except StopIteration:
            return {
                "exists": True,
                "headers": [],
                "rows": [],
                "total_rows": 0,
                "preview_rows": 0,
                "preview_limit": max_rows,
            }

        for row in reader:
            total_rows += 1
            if len(rows) < max_rows:
                rows.append(row)

    return {
        "exists": True,
        "headers": headers,
        "rows": rows,
        "total_rows": total_rows,
        "preview_rows": len(rows),
        "preview_limit": max_rows,
    }

def run_script(script_path: Path, custom_options: str) -> dict[str, Any]:
    defaults = get_default_options()
    custom_tokens = parse_custom_options(custom_options)
    final_args = merge_options(defaults, custom_tokens)

    cmd = [sys.executable, str(script_path), *final_args]
    log_line(f"Executing {script_path.name} | args={' '.join(final_args) if final_args else '(none)'}")

    try:
        result = subprocess.run(
            cmd,
            cwd=str(SCRIPTS_DIR),
            capture_output=True,
            text=True,
            timeout=SCRIPT_TIMEOUT_SECONDS,
            env={
                **os.environ,
                "SCRIPTS_DIR": str(SCRIPTS_DIR),
                "CSVS_DIR": str(CSVS_DIR),
                "OPTIONS_DIR": str(OPTIONS_DIR),
            },
        )
    except subprocess.TimeoutExpired as exc:
        log_line(f"Script timeout: {script_path.name}")
        log_block(f"PARTIAL STDOUT from {script_path.name}:", exc.stdout or "")
        log_block(f"PARTIAL STDERR from {script_path.name}:", exc.stderr or "")
        raise HTTPException(status_code=408, detail=f"Script timed out: {script_path.name}")
    except Exception as exc:
        log_line(f"Execution exception for {script_path.name}: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=500, detail=f"Execution failed: {exc}")

    log_block(f"STDOUT from {script_path.name}:", result.stdout or "")
    log_block(f"STDERR from {script_path.name}:", result.stderr or "")

    if result.returncode == 0:
        log_line(f"Script succeeded: {script_path.name} (exit {result.returncode})")
    else:
        log_line(f"Script failed: {script_path.name} (exit {result.returncode})")

    csv_path = csv_for_script(script_path.name)
    return {
        "returncode": result.returncode,
        "csv_exists": csv_path.exists(),
        "effective_args": final_args,
    }

class RunRequest(BaseModel):
    script: str
    custom_options: str = ""

class SaveDefaultsRequest(BaseModel):
    org_id: str = ""
    exclude_folders: list[str] = Field(default_factory=list)

class AddScriptRequest(BaseModel):
    script_name: str
    resource_name: str
    script_content: str
    overwrite: bool = False

@app.get("/", response_class=HTMLResponse)
def home() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))

@app.get("/logs", response_class=HTMLResponse)
def logs_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "logs.html").read_text(encoding="utf-8"))

@app.get("/api/scripts")
def api_scripts() -> dict[str, Any]:
    labels = get_resource_labels()
    items = []
    for p in list_script_files():
        stem = p.stem
        csv_path = csv_for_script(p.name)
        csv_exists = csv_path.exists()
        csv_updated_at = None

        if csv_exists:
            csv_updated_at = datetime.fromtimestamp(
                csv_path.stat().st_mtime,
                tz=timezone.utc,
            ).isoformat()

        items.append(
            {
                "script_name": p.name,
                "stem": stem,
                "resource_name": stem_to_label(stem, labels),
                "csv_exists": csv_exists,
                "csv_name": csv_path.name,
                "csv_updated_at": csv_updated_at,
            }
        )
    return {"scripts": items}

@app.get("/api/default-options")
def api_default_options() -> dict[str, Any]:
    return get_default_options()

@app.post("/api/default-options")
def save_default_options(payload: SaveDefaultsRequest) -> dict[str, Any]:
    data = {
        "org_id": payload.org_id.strip(),
        "exclude_folders": [x.strip() for x in payload.exclude_folders if x.strip()],
    }
    write_json(DEFAULT_OPTIONS_PATH, data)
    log_line("Default options updated")
    return {"ok": True, "defaults": data}

@app.get("/api/readme")
def api_readme() -> dict[str, str]:
    if not README_PATH.exists():
        return {"html": "<p>No README.md found in /persistent/scripts.</p>"}
    md_text = README_PATH.read_text(encoding="utf-8")
    html = markdown.markdown(md_text, extensions=["fenced_code", "tables", "sane_lists"])
    return {"html": html}

@app.get("/api/logs")
def api_logs(limit: int = Query(default=5000, ge=1, le=50000)) -> dict[str, str]:
    if not EXECUTION_LOG_PATH.exists():
        return {"logs": ""}
    content = EXECUTION_LOG_PATH.read_text(encoding="utf-8")
    lines = content.splitlines()
    return {"logs": "\n".join(lines[-limit:])}

@app.get("/api/csv/{script_stem}")
def api_csv_preview(script_stem: str) -> dict[str, Any]:
    return csv_preview(CSVS_DIR / f"{script_stem}.csv")

@app.get("/api/csv/{script_stem}/download")
def api_csv_download(script_stem: str):
    csv_path = CSVS_DIR / f"{script_stem}.csv"
    if not csv_path.exists():
        raise HTTPException(status_code=404, detail="CSV not found")
    return FileResponse(path=str(csv_path), filename=csv_path.name, media_type="text/csv")

@app.post("/api/run")
def api_run(payload: RunRequest) -> dict[str, Any]:
    script_name = sanitize_script_filename(payload.script)
    script_path = SCRIPTS_DIR / script_name
    if not script_path.exists():
        raise HTTPException(status_code=404, detail="Script not found")

    if not run_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Another script is already running")

    try:
        result = run_script(script_path, payload.custom_options)
        preview = csv_preview(csv_for_script(script_name))
        return {
            "ok": result["returncode"] == 0,
            "returncode": result["returncode"],
            "csv_exists": result["csv_exists"],
            "preview": preview,
            "effective_args": result["effective_args"],
        }
    finally:
        run_lock.release()

@app.post("/api/scripts")
def api_add_script(payload: AddScriptRequest) -> dict[str, Any]:
    try:
        script_name = sanitize_script_filename(payload.script_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    resource_name = payload.resource_name.strip()
    script_content = payload.script_content.strip()

    if not resource_name:
        raise HTTPException(status_code=400, detail="Resource name is required")
    if not script_content:
        raise HTTPException(status_code=400, detail="Script content is required")

    script_path = SCRIPTS_DIR / script_name
    exists = script_path.exists()
    if exists and not payload.overwrite:
        raise HTTPException(status_code=409, detail="A script with this name already exists. Confirm overwrite to replace it.")

    script_path.write_text(script_content + "\n", encoding="utf-8")
    labels = get_resource_labels()
    labels[Path(script_name).stem] = resource_name
    write_json(RESOURCE_LABELS_PATH, labels)
    log_line(f"Script {'overwritten' if exists else 'created'}: {script_name} | resource={resource_name}")
    return {"ok": True, "script_name": script_name, "overwritten": exists}
