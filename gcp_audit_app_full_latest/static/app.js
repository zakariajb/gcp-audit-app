const el = (id) => document.getElementById(id);

const state = {
  scripts: [],
  selectedStem: "",
  selectedScriptName: ""
};

async function api(url, options = {}) {
  const res = await fetch(url, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Request failed: ${res.status}`);
  return data;
}

function showToast(message) {
  const toast = el("toast");
  toast.textContent = message;
  toast.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => toast.classList.add("hidden"), 3200);
}

function parseList(text) {
  return (text || "").split(/[\s,]+/).map(v => v.trim()).filter(Boolean);
}

async function loadDefaults() {
  const data = await api("/api/default-options");
  const org = el("defaultOrgId");
  const folders = el("defaultExcludeFolders");
  if (org) org.value = data.org_id || "";
  if (folders) folders.value = (data.exclude_folders || []).join("\n");
}

async function saveDefaults() {
  const payload = {
    org_id: el("defaultOrgId")?.value.trim() || "",
    exclude_folders: parseList(el("defaultExcludeFolders")?.value || "")
  };
  await api("/api/default-options", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  showToast("Default options saved.");
}

function formatDateTime(value) {
  if (!value) return "Unknown";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString();
}

function renderScripts(scripts, preferredStem = "") {
  const select = el("resourceSelect");
  const previousStem = preferredStem || state.selectedStem || "";
  if (!select) return;
  select.innerHTML = "";

  scripts.forEach((item) => {
    const opt = document.createElement("option");
    opt.value = item.stem;
    opt.dataset.scriptName = item.script_name;
    opt.textContent = item.resource_name;
    select.appendChild(opt);
  });

  if (scripts.length) {
    const selectedItem = scripts.find((item) => item.stem === previousStem) || scripts[0];
    state.selectedStem = selectedItem.stem;
    state.selectedScriptName = selectedItem.script_name;
    select.value = selectedItem.stem;
    updateResourceHeader();
  } else {
    state.selectedStem = "";
    state.selectedScriptName = "";
    if (el("resourceTitle")) el("resourceTitle").textContent = "Audit data";
    if (el("resourceMeta")) el("resourceMeta").textContent = "No scripts found in /persistent/scripts.";
  }
}

async function loadScripts(preferredStem = "") {
  const data = await api("/api/scripts");
  state.scripts = data.scripts || [];
  renderScripts(state.scripts, preferredStem);
  if (state.selectedStem) await loadPreview();
}

function updateResourceHeader() {
  const current = state.scripts.find(s => s.stem === state.selectedStem);
  if (!current) return;

  if (el("resourceTitle")) el("resourceTitle").textContent = current.resource_name;

  const meta = el("resourceMeta");
  if (!meta) return;

  if (current.csv_exists) {
    const updated = formatDateTime(current.csv_updated_at);
    meta.textContent = `Current data file: ${current.csv_name} • Last updated: ${updated}`;
  } else {
    meta.textContent = `No CSV found yet. Expected file: ${current.csv_name}`;
  }
}

function setLoading(isLoading) {
  const overlay = el("loadingOverlay");
  if (overlay) overlay.classList.toggle("hidden", !isLoading);
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function renderTable(preview) {
  const empty = el("emptyState");
  const wrap = el("tableWrap");
  const table = el("resultsTable");
  const summary = el("resultsSummary");

  if (!empty || !wrap || !table) return;

  if (!preview || !preview.exists || !preview.headers?.length) {
    empty.classList.remove("hidden");
    empty.innerHTML = "No data yet.";
    wrap.classList.add("hidden");
    table.innerHTML = "";
    if (summary) summary.textContent = "No preview available.";
    return;
  }

  const shown = preview.preview_rows ?? preview.rows.length ?? 0;
  const total = preview.total_rows ?? shown;

  if (total === 0) {
    wrap.classList.add("hidden");
    table.innerHTML = "";
    empty.classList.remove("hidden");
    empty.innerHTML = `
      <div class="zero-state">
        <div class="big-zero">0</div>
        <div class="zero-label">No resources found</div>
      </div>
    `;
    if (summary) summary.textContent = "The CSV was generated successfully, but it contains 0 rows.";
    return;
  }

  empty.classList.add("hidden");
  wrap.classList.remove("hidden");

  const thead = `<thead><tr>${preview.headers.map(h => `<th>${escapeHtml(h)}</th>`).join("")}</tr></thead>`;
  const tbody = `<tbody>${preview.rows.map(row => `<tr>${row.map(cell => `<td>${escapeHtml(String(cell ?? ""))}</td>`).join("")}</tr>`).join("")}</tbody>`;
  table.innerHTML = thead + tbody;

  if (summary) {
    if (total > shown) {
      summary.textContent = `Showing ${shown} of ${total} rows. Scroll inside the table to inspect the preview, or download the CSV for the full dataset.`;
    } else {
      summary.textContent = `Showing ${shown} row${shown === 1 ? "" : "s"} in the preview.`;
    }
  }
}

async function loadPreview() {
  if (!state.selectedStem) return;
  updateResourceHeader();
  const data = await api(`/api/csv/${encodeURIComponent(state.selectedStem)}`);
  renderTable(data);
}

async function refreshSelected() {
  if (!state.selectedScriptName) {
    showToast("No script selected.");
    return;
  }

  const currentStem = state.selectedStem;
  setLoading(true);

  try {
    const payload = {
      script: state.selectedScriptName,
      custom_options: el("customOptionsInput")?.value.trim() || ""
    };

    const data = await api("/api/run", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload)
    });

    const effective = el("effectiveArgs");
    if (effective) {
      effective.textContent = data.effective_args?.length ? data.effective_args.join(" ") : "(none)";
    }

    renderTable(data.preview);
    showToast(data.ok ? "Audit refreshed." : `Script exited with code ${data.returncode}. Check Logs.`);
    await loadScripts(currentStem);
  } catch (err) {
    showToast(err.message);
  } finally {
    setLoading(false);
  }
}

function downloadSelected() {
  if (!state.selectedStem) {
    showToast("No resource selected.");
    return;
  }
  window.location.href = `/api/csv/${encodeURIComponent(state.selectedStem)}/download`;
}

async function loadReadme() {
  try {
    const data = await api("/api/readme");
    const content = el("readmeContent");
    if (content) content.innerHTML = data.html;
  } catch (err) {
    const content = el("readmeContent");
    if (content) content.innerHTML = `<p class="muted">${escapeHtml(err.message)}</p>`;
  }
}

async function addScript() {
  const scriptName = el("newScriptName")?.value.trim() || "";
  const resourceName = el("newResourceName")?.value.trim() || "";
  const scriptContent = el("newScriptContent")?.value || "";

  if (!scriptName || !resourceName || !scriptContent.trim()) {
    showToast("Script name, resource name, and script content are required.");
    return;
  }

  try {
    await api("/api/scripts", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        script_name: scriptName,
        resource_name: resourceName,
        script_content: scriptContent,
        overwrite: false
      })
    });
    showToast("Script added.");
    if (el("newScriptName")) el("newScriptName").value = "";
    if (el("newResourceName")) el("newResourceName").value = "";
    if (el("newScriptContent")) el("newScriptContent").value = "";
    await loadScripts(state.selectedStem);
  } catch (err) {
    if (String(err.message).toLowerCase().includes("already exists")) {
      const confirmed = window.confirm("A script with this name already exists. Do you want to overwrite it?");
      if (!confirmed) return;

      await api("/api/scripts", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          script_name: scriptName,
          resource_name: resourceName,
          script_content: scriptContent,
          overwrite: true
        })
      });
      showToast("Script overwritten.");
      await loadScripts(state.selectedStem);
      return;
    }
    showToast(err.message);
  }
}

function toggleSettings(force) {
  const drawer = el("settingsDrawer");
  if (!drawer) return;
  const shouldShow = typeof force === "boolean" ? force : drawer.classList.contains("hidden");
  drawer.classList.toggle("hidden", !shouldShow);
}

function bindEvents() {
  el("settingsToggle")?.addEventListener("click", async () => {
    toggleSettings();
    if (!el("settingsDrawer")?.classList.contains("hidden")) {
      await loadDefaults();
    }
  });

  el("settingsClose")?.addEventListener("click", () => toggleSettings(false));
  el("reloadDefaultsBtn")?.addEventListener("click", loadDefaults);
  el("saveDefaultsBtn")?.addEventListener("click", saveDefaults);
  el("addScriptBtn")?.addEventListener("click", addScript);
  el("refreshBtn")?.addEventListener("click", refreshSelected);
  el("downloadBtn")?.addEventListener("click", downloadSelected);

  el("toggleOverrideBtn")?.addEventListener("click", () => {
    el("overridePanel")?.classList.toggle("hidden");
  });

  el("resourceSelect")?.addEventListener("change", async (e) => {
    const stem = e.target.value;
    const item = state.scripts.find(s => s.stem === stem);
    state.selectedStem = stem;
    state.selectedScriptName = item?.script_name || "";
    updateResourceHeader();
    if (el("effectiveArgs")) el("effectiveArgs").textContent = "(none)";
    await loadPreview();
  });
}

async function init() {
  bindEvents();
  await Promise.all([loadDefaults(), loadScripts(), loadReadme()]);
}

window.addEventListener("DOMContentLoaded", init);
