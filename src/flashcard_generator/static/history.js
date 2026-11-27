// Live History page: polls /api/runs and redraws the table when a run is saved.
// All text is inserted with textContent, never as HTML.
const POLL_MS = 4000;
const DEFAULT_COLUMNS = [
  "created_at", "run_id", "notes_label", "notes_sha256", "mode", "model", "status", "requests", "total_tokens", "duration_s",
  "card_count", "coverage_pct", "source_verified_pct", "card_source_verified_pct", "variant", "tokens_per_card", "seconds_per_card",
  "git_dirty", "error_code",
];
const $ = (selector) => document.querySelector(selector);

let runs = [];
let version = null;
let selected = null;      // run_id being shown in the detail section
let userPicked = false;   // once you click a run, stop jumping to the newest one

function format(column, value) {
  if (value === null || value === undefined || value === "") return "—";
  if (column === "git_dirty") return value ? "dirty" : "clean";
  if (typeof value === "number" && !Number.isInteger(value)) return value.toFixed(2);
  return String(value);
}

function cell(tag, text, isNumber) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (isNumber) el.className = "num";
  return el;
}

// Draw rows (a list of objects) into a <table>. `columns` picks and orders the keys.
function drawTable(table, rows, columns, options = {}) {
  table.replaceChildren();
  if (!rows.length) {
    const row = table.insertRow();
    row.append(cell("td", options.empty || "No rows."));
    return;
  }
  const head = table.createTHead().insertRow();
  for (const column of columns) head.append(cell("th", column));
  const body = table.createTBody();
  for (const item of rows) {
    const row = body.insertRow();
    for (const column of columns) {
      let value = item[column];
      let text = format(column, value);
      const isId = column === "run_id" || column.endsWith("_sha256");
      if (isId && !options.fullIds && typeof value === "string") text = value.slice(0, column === "run_id" ? 8 : 10);
      const td = cell("td", text, typeof value === "number");
      if (isId) td.title = String(value);
      row.append(td);
    }
    if (options.onClick) {
      row.className = "clickable" + (options.isSelected && options.isSelected(item) ? " selected" : "");
      row.addEventListener("click", () => options.onClick(item));
    }
  }
}

function drawRuns() {
  const all = $("#all-columns").checked;
  const columns = all && runs.length ? Object.keys(runs[0]) : DEFAULT_COLUMNS;
  drawTable($("#runs-table"), runs, columns, {
    empty: "No runs saved yet. Generate some cards on the Run page.",
    fullIds: all,
    onClick: (run) => { userPicked = true; select(run.run_id); },
    isSelected: (run) => run.run_id === selected,
  });
}

async function select(runId) {
  selected = runId;
  drawRuns();
  $("#detail-title").textContent = "Run " + runId.slice(0, 8);
  $("#detail-note").textContent = "";
  try {
    const response = await fetch("/api/runs/" + encodeURIComponent(runId));
    if (!response.ok) throw new Error("not found");
    const detail = await response.json();
    if (selected !== runId) return;  // another run was clicked meanwhile
    drawTable($("#usage-table"), detail.stage_usage, Object.keys(detail.stage_usage[0] || {}), { empty: "No requests recorded." });
    drawTable($("#cards-table"), detail.cards, Object.keys(detail.cards[0] || {}), { empty: "No cards saved for this run." });
    drawTable($("#facts-table"), detail.facts, Object.keys(detail.facts[0] || {}), { empty: "No facts saved for this run (single-prompt runs have none)." });
  } catch {
    $("#detail-note").textContent = "Could not load this run.";
  }
}

function drawStatus(data) {
  const time = new Date().toLocaleTimeString();
  $("#live-status").textContent = "Live · " + data.runs.length + " saved run" + (data.runs.length === 1 ? "" : "s") + " · updated " + time;
  const job = $("#active-job");
  job.hidden = !data.active;
  if (data.active) job.textContent = "Generation " + data.active.status + ": " + data.active.progress;
}

async function poll() {
  if (document.hidden) return;
  try {
    const response = await fetch("/api/runs");
    if (!response.ok) throw new Error("bad response");
    const data = await response.json();
    drawStatus(data);
    if (data.version !== version) {
      version = data.version;
      runs = data.runs;
      // Follow the newest run until you click one yourself.
      if (runs.length && (!userPicked || !runs.some((run) => run.run_id === selected))) {
        select(runs[0].run_id);
      } else {
        drawRuns();
      }
    }
  } catch {
    $("#live-status").textContent = "Lost connection to the app. Retrying…";
  }
}

$("#all-columns").addEventListener("change", drawRuns);
document.addEventListener("visibilitychange", poll);
poll();
setInterval(poll, POLL_MS);
