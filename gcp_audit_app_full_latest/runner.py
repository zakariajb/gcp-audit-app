import csv
import json
import os
import subprocess
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS_DIR = Path(os.getenv("SCRIPTS_DIR", "/persistent/scripts")).resolve()
CSVS_DIR = Path(os.getenv("CSVS_DIR", "/persistent/csvs")).resolve()
OPTIONS_DIR = Path(os.getenv("OPTIONS_DIR", "/persistent/options")).resolve()
SCRIPT_TIMEOUT_SECONDS = int(os.getenv("SCRIPT_TIMEOUT_SECONDS", "300"))
CONTINUE_ON_ERROR = os.getenv("CONTINUE_ON_ERROR", "true").lower() == "true"

for p in (SCRIPTS_DIR, CSVS_DIR, OPTIONS_DIR):
    p.mkdir(parents=True, exist_ok=True)

DEFAULT_OPTIONS_PATH = OPTIONS_DIR / "default_options.json"
EXECUTION_LOG_PATH = OPTIONS_DIR / "execution.log"
SUMMARY_PATH = OPTIONS_DIR / "last_batch_summary.json"

DEFAULT_OPTIONS = {"org_id": "", "exclude_folders": []}

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

def log_line(message: str) -> None:
    line = f"[{utc_now()}] {message}"
    print(line, file=sys.stdout, flush=True)
    with EXECUTION_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")

def log_separator(char: str = "#", width: int = 52) -> None:
    log_line(char * width)

def log_banner(message: str) -> None:
    log_separator("#")
    log_line(message)
    log_separator("#")

def log_block(title: str, content):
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

def read_defaults():
    if not DEFAULT_OPTIONS_PATH.exists():
        return dict(DEFAULT_OPTIONS)
    try:
        data = json.loads(DEFAULT_OPTIONS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return dict(DEFAULT_OPTIONS)
        return {
            "org_id": str(data.get("org_id", "") or ""),
            "exclude_folders": [str(x).strip() for x in data.get("exclude_folders", []) if str(x).strip()],
        }
    except Exception as exc:
        log_line(f"Failed to read default options: {type(exc).__name__}: {exc}")
        return dict(DEFAULT_OPTIONS)

def build_default_args():
    defaults = read_defaults()
    args = []
    if defaults.get("org_id"):
        args.extend(["--org-id", str(defaults["org_id"])])
    for folder in defaults.get("exclude_folders", []):
        args.extend(["--exclude-folder", str(folder)])
    return args

def list_scripts():
    return sorted(
        [p for p in SCRIPTS_DIR.glob("*.py") if p.is_file() and not p.name.startswith("_")],
        key=lambda p: p.name.lower(),
    )

def expected_csv_for(script_path: Path) -> Path:
    return CSVS_DIR / f"{script_path.stem}.csv"

def summarize_csv(csv_path: Path):
    if not csv_path.exists():
        return {"exists": False, "rows": 0, "headers": []}
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            headers = next(reader, [])
            row_count = sum(1 for _ in reader)
        return {"exists": True, "rows": row_count, "headers": headers}
    except Exception as exc:
        log_line(f"Failed to summarize CSV {csv_path.name}: {type(exc).__name__}: {exc}")
        return {"exists": True, "rows": None, "headers": []}

def run_one(script_path: Path, default_args):
    cmd = [sys.executable, str(script_path), *default_args]
    csv_path = expected_csv_for(script_path)
    before_mtime = csv_path.stat().st_mtime if csv_path.exists() else None

    log_banner(f"RUNNING SCRIPT: {script_path.name}")
    log_line(f"Command: {' '.join(cmd)}")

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
        log_banner(f"SCRIPT {script_path.name} FINISHED WITH STATUS: TIMEOUT")
        return {
            "script": script_path.name,
            "status": "timeout",
            "returncode": None,
            "csv": summarize_csv(csv_path),
        }
    except Exception as exc:
        log_line(f"Batch exception for {script_path.name}: {type(exc).__name__}: {exc}")
        log_block(f"TRACEBACK for {script_path.name}:", traceback.format_exc())
        log_banner(f"SCRIPT {script_path.name} FINISHED WITH STATUS: EXCEPTION")
        return {
            "script": script_path.name,
            "status": "exception",
            "returncode": None,
            "csv": summarize_csv(csv_path),
        }

    log_block(f"STDOUT from {script_path.name}:", result.stdout or "")
    log_block(f"STDERR from {script_path.name}:", result.stderr or "")

    status = "success" if result.returncode == 0 else "failed"
    log_line(f"Script return code: {result.returncode}")
    log_banner(f"SCRIPT {script_path.name} FINISHED WITH STATUS: {status.upper()}")

    after_mtime = csv_path.stat().st_mtime if csv_path.exists() else None
    csv_summary = summarize_csv(csv_path)
    csv_summary["updated"] = after_mtime is not None and after_mtime != before_mtime

    return {
        "script": script_path.name,
        "status": status,
        "returncode": result.returncode,
        "csv": csv_summary,
    }

def main():
    start = utc_now()
    scripts = list_scripts()
    default_args = build_default_args()

    log_banner("BATCH START")
    log_line(f"Scripts directory: {SCRIPTS_DIR}")
    log_line(f"CSV directory: {CSVS_DIR}")
    log_line(f"Options directory: {OPTIONS_DIR}")
    log_line(f"Discovered {len(scripts)} script(s)")
    log_line(f"Default batch args: {' '.join(default_args) if default_args else '(none)'}")

    results = []

    for script_path in scripts:
        result = run_one(script_path, default_args)
        results.append(result)

        if result["status"] != "success" and not CONTINUE_ON_ERROR:
            log_line("Stopping batch because CONTINUE_ON_ERROR=false")
            break

    summary = {
        "started_at": start,
        "finished_at": utc_now(),
        "scripts_total": len(scripts),
        "scripts_executed": len(results),
        "success_count": sum(1 for r in results if r["status"] == "success"),
        "failure_count": sum(1 for r in results if r["status"] != "success"),
        "results": results,
    }

    SUMMARY_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    log_line(f"Batch summary written to {SUMMARY_PATH}")
    log_banner("BATCH END")

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
