async function loadLogs() {
  const res = await fetch("/api/logs");
  const data = await res.json();
  document.getElementById("logsContent").textContent = data.logs || "No logs yet.";
}

document.getElementById("reloadLogsBtn").addEventListener("click", loadLogs);
window.addEventListener("DOMContentLoaded", loadLogs);
