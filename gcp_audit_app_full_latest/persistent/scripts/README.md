# How to use the Resource Audit Portal

## Purpose

This portal lets you:

- choose a resource to audit
- view the latest CSV data already available
- refresh that resource manually
- download the CSV
- view logs
- manage default options
- add new scripts

---

## Main areas of the interface

### Resource selector

On the left side, use the dropdown to choose the resource you want to inspect.

The selected resource controls:

- which CSV preview is shown
- which script runs when you click **Refresh**
- which CSV is downloaded when you click **Download Data**

### Results area

On the right side, the application shows the CSV preview for the selected resource.

If the CSV exists and contains rows, you will see a table.

If the CSV exists but contains zero rows, the app shows a large `0`.

If there is no CSV yet, the app shows that no data is available yet.

---

## Refresh button

The **Refresh** button runs the selected script immediately.

Use it when you want to get fresh data for the currently selected resource.

After the script finishes:

- the CSV preview is updated
- the resource stays selected
- the “last updated” text is refreshed

---

## Download Data button

The **Download Data** button downloads the full CSV file for the selected resource.

Use it when you want to analyze the data outside the portal.

---

## Last updated text

Under the resource title, the application shows information like:

```text
Current data file: list_vms.csv • Last updated: ...
```

This indicates when the CSV file for that resource was last updated.

This helps you know whether the displayed data is recent or old.

---

## Settings button

The **Settings** button opens the settings panel.

This is where you can manage default options used by scripts.

Typical examples:

- organization ID
- excluded folders

These values are applied automatically to scripts unless you override them for a specific manual run.

---

## Override options

The **Override options** button lets you enter custom flags for the current manual execution only.

Use this when you want to temporarily change parameters for one script run without changing the saved defaults.

---

## Logs button

The **Logs** button opens the logs page.

Use it to see:

- script execution start
- stdout
- stderr
- return codes
- failures
- batch execution messages

This is the main place to troubleshoot issues.

---

## Add script

Inside **Settings**, you can add a new script.

To do that, provide:

- a script name, for example `list_new_resource.py`
- a resource display name
- the Python code

Once saved, the new script becomes available in the resource dropdown.

---

## Important rule for scripts

If you add a script, it must write its CSV output to:

```text
/persistent/csvs/<same_script_name>.csv
```

Example:

- script: `list_vms.py`
- CSV: `list_vms.csv`

If the CSV name does not match the script name, the portal will not associate the data correctly.

---

## Good to know

- the portal is mainly for manual use and viewing results
- the daily execution of all scripts is handled separately by the scheduled batch job
- logs remain available in the Logs page for troubleshooting
- resource names shown in the UI are friendly labels, not necessarily the raw script filenames
