# Application Developer README

## Purpose

This document explains the application code itself:

- backend structure
- frontend structure
- how scripts are discovered
- how CSV data is previewed
- how manual execution works
- how the UI interacts with the backend

This README focuses on the **application layer**, not on Terraform infrastructure.

---

## Application split

The codebase is intentionally split into two execution roles:

### `app.py`

`app.py` powers the interactive web application.

Responsibilities:

- serve the UI
- list available resource scripts
- expose script metadata to the frontend
- read and save default options
- render the README shown inside the UI
- execute one selected script manually
- preview the matching CSV
- download the matching CSV
- expose logs to the logs page
- let users add new scripts

### `runner.py`

`runner.py` is the batch executor.

Responsibilities:

- scan all scripts
- run them sequentially
- use default options
- produce logs and summaries

It is meant for the Cloud Run Job, not for user interaction.

---

## Backend structure in `app.py`

### Directories

The backend uses three persistent directories:

```text
/persistent/scripts
/persistent/csvs
/persistent/options
```

These are exposed through environment variables:

- `SCRIPTS_DIR`
- `CSVS_DIR`
- `OPTIONS_DIR`

### Files used by the backend

#### Scripts
Stored in:

```text
/persistent/scripts
```

#### CSV outputs
Stored in:

```text
/persistent/csvs
```

#### Default options
Stored in:

```text
/persistent/options/default_options.json
```

#### Resource labels
Stored in:

```text
/persistent/options/resource_labels.json
```

#### Execution logs
Stored in:

```text
/persistent/options/execution.log
```

#### UI documentation source
Stored in:

```text
/persistent/scripts/README.md
```

---

## Main backend APIs

### `GET /api/scripts`

Returns the list of available scripts.

This endpoint scans `SCRIPTS_DIR` dynamically and returns for each script:

- script filename
- script stem
- user-friendly resource name
- whether a CSV exists
- CSV filename
- CSV last modification time

The frontend uses this endpoint to populate the resource dropdown.

### `GET /api/default-options`

Returns the saved default options.

### `POST /api/default-options`

Saves the default options configured through the Settings panel.

### `GET /api/readme`

Loads the Markdown README from the scripts folder and converts it to HTML for display in the UI.

### `GET /api/logs`

Returns the execution log content for the Logs page.

### `GET /api/csv/{script_stem}`

Loads a preview of the CSV for the given resource.

This endpoint does not return the full file blindly.  
It returns a bounded preview with:

- headers
- rows
- total row count
- preview row count
- preview limit

This protects the UI from crashing on large CSV files.

### `GET /api/csv/{script_stem}/download`

Downloads the full CSV file.

### `POST /api/run`

Runs one selected script manually.

This is the endpoint used by the **Refresh** button in the UI.

### `POST /api/scripts`

Adds a new script from the UI.

---

## How script discovery works

The backend discovers scripts by scanning:

```text
/persistent/scripts/*.py
```

It ignores files that are not Python scripts.

The script name without `.py` is the script stem.

Example:

- file: `list_vms.py`
- stem: `list_vms`

That stem is used everywhere:

- label lookup
- CSV matching
- frontend resource identity

---

## How resource names are displayed

Friendly names are resolved through `resource_labels.json`.

Example:

```json
{
  "list_vms": "Virtual Machines",
  "list_SA": "Service Accounts"
}
```

When a script is listed:

1. the backend extracts its stem
2. the backend checks if that stem exists in the labels map
3. if yes, that label is returned
4. if not, the backend generates a fallback readable name

---

## CSV contract

Every script is expected to write exactly one main CSV to:

```text
/persistent/csvs/<script_stem>.csv
```

Examples:

- `list_vms.py` → `list_vms.csv`
- `list_gcs.py` → `list_gcs.csv`

If the file name does not match the script stem, the frontend will not associate the CSV to the right resource.

---

## Frontend structure

The frontend is mainly composed of:

- `static/index.html`
- `static/styles.css`
- `static/app.js`
- `static/logs.html`
- `static/logs.js`

### `index.html`

Contains:

- top bar
- settings drawer
- resource selector
- manual action buttons
- results panel
- README section

### `styles.css`

Defines:

- layout
- modern card styling
- responsive behavior
- results area
- scrollable table preview
- zero-row display
- logs page styling

### `app.js`

Contains the interactive logic.

Main responsibilities:

- load scripts
- preserve dropdown selection after refresh
- load CSV preview
- refresh a script manually
- download CSV
- save default options
- add scripts
- render zero-state when CSV has 0 rows
- display the resource “last updated” timestamp

### `logs.html` and `logs.js`

These files power the logs page.

---

## How the frontend uses backend data

### Resource dropdown

At page load, the frontend calls:

```text
GET /api/scripts
```

The response is used to populate the dropdown.

### Resource header

When a resource is selected, the frontend shows:

- the resource label
- CSV filename
- CSV last updated time if available

### Preview loading

The frontend calls:

```text
GET /api/csv/<script_stem>
```

and renders a bounded preview table.

### Refresh button

The Refresh button calls:

```text
POST /api/run
```

with:

- the selected script name
- optional custom options entered by the user

Then the frontend reloads the script list and restores the same dropdown selection.

### Download button

The Download button simply opens:

```text
GET /api/csv/<script_stem>/download
```

### Settings panel

The Settings panel is the only place where default options are viewed and modified.

These defaults are saved in `default_options.json`.

### Add script flow

The Add Script form sends:

```text
POST /api/scripts
```

The backend writes the script, updates label mapping, and the frontend reloads the resource list.

---

## Performance protections

The app includes several protections against large datasets.

### CSV preview limit

The backend only returns a preview subset of the CSV.

### Scrollable preview table

The frontend limits the height of the result panel and makes the table scrollable.

### Zero-row special display

If the CSV exists but contains 0 rows, the app shows a large `0` instead of an empty table.

---

## Manual execution logic

When a user clicks Refresh:

1. the frontend sends the selected script and custom options
2. the backend merges default options and custom options
3. the backend runs the selected Python script
4. stdout and stderr are logged
5. the backend reloads the CSV preview
6. the frontend refreshes the displayed data while preserving the selected resource

---

## Logging behavior

Both the service and the batch runner write into the same execution log file.

This gives one unified operational log surface.

The frontend logs page simply reads the recent content and displays it.

---

## Summary

The application code is centered around a very simple contract:

- scripts live in `/persistent/scripts`
- CSVs live in `/persistent/csvs`
- options and logs live in `/persistent/options`

The frontend dynamically adapts to whatever scripts exist and lets users operate on them without any hardcoded list of resources in the UI.
