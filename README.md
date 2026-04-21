# GCP Resource Audit Platform

![Screenshot](screenshot.png)

## Overview

This repository contains a **GCP resource audit platform** built around two execution modes:

- a **Cloud Run service** that provides the web interface
- a **Cloud Run Job** that executes all audit scripts sequentially on a schedule

The platform is designed to let you:

- audit GCP resources across projects
- store audit results as CSV files
- view and download the latest audit data from a web interface
- run a single audit manually from the UI
- run all audits automatically through a scheduled batch job
- extend the platform by adding new scripts over time

---

## High-level architecture

The platform is split into the following components:

### 1. Cloud Run service

The Cloud Run service hosts the web application.

Its role is to provide:

- the frontend UI
- manual execution of a single script
- CSV preview
- CSV download
- settings management
- script management
- logs visualization

This service is intended for interactive use by authenticated users and is protected by **Identity-Aware Proxy (IAP)**.

### 2. Cloud Run Job

The Cloud Run Job is the batch execution component.

Its role is to:

- scan the scripts directory
- apply default options
- run all scripts sequentially
- log execution results
- continue even if one script fails
- write a batch summary

This job is not used directly by end users. It is triggered by Cloud Scheduler through the Cloud Run Jobs API. Cloud Run documents scheduled job execution as a native pattern for batch workloads. :contentReference[oaicite:0]{index=0}

### 3. Cloud Scheduler

Cloud Scheduler triggers the Cloud Run Job on a cron schedule.

Typical use case:

- every day at midnight
- start one Cloud Run Job execution
- let `runner.py` execute all scripts sequentially

Cloud Scheduler is designed to execute scheduled units of work at fixed times or intervals. :contentReference[oaicite:1]{index=1}

### 4. IAP

The web application is protected by **Identity-Aware Proxy (IAP)**.

IAP protects the **Cloud Run service** used for the UI, so only authorized users can access the application in the browser.

Important distinction:

- **Cloud Run service** → protected by IAP
- **Cloud Run Job** → not invoked through IAP, but through the Cloud Run Jobs control-plane API

### 5. Persistent storage

The platform relies on a **GCS bucket used as persistent storage** for application data. In the runtime model used by the application, the persistent content is exposed through this logical structure:

```text
/persistent/
  scripts/
  csvs/
  options/

## Local run

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export SCRIPTS_DIR=$(pwd)/sample_persistent/scripts
export CSVS_DIR=$(pwd)/sample_persistent/csvs
export OPTIONS_DIR=$(pwd)/sample_persistent/options
uvicorn app:app --reload
```

## Notes

- Each script should write its CSV into `CSVS_DIR`
- The app expects `<script_stem>.csv` for `<script_stem>.py`
- If a script with the same name is added from the UI, the user is prompted before overwrite
