/* query-lens dashboard - plain DOM, no build step */

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const EXAMPLES = [
  {
    label: "orders for one user (no index on user_id)",
    sql: "SELECT id, status, total_cents, created_at\nFROM orders\nWHERE user_id = 1234\nORDER BY created_at DESC\nLIMIT 20",
  },
  {
    label: "revenue by status over a date range",
    sql: "SELECT status, COUNT(*) AS orders, SUM(total_cents) / 100.0 AS revenue\nFROM orders\nWHERE created_at >= '2026-01-01'\nGROUP BY status\nORDER BY revenue DESC",
  },
  {
    label: "orders per country (join, full scan)",
    sql: "SELECT u.country, COUNT(*) AS orders\nFROM orders o\nJOIN users u ON u.id = o.user_id\nWHERE o.status = 'paid'\nGROUP BY u.country\nORDER BY orders DESC\nLIMIT 10",
  },
  {
    label: "checkout events in a range",
    sql: "SELECT id, user_id, created_at\nFROM events\nWHERE kind = 'checkout' AND created_at > '2026-05-01'\nORDER BY created_at DESC\nLIMIT 50",
  },
  {
    label: "top products by units sold",
    sql: "SELECT p.name, SUM(oi.quantity) AS units\nFROM order_items oi\nJOIN products p ON p.id = oi.product_id\nGROUP BY p.id\nORDER BY units DESC\nLIMIT 10",
  },
];

const state = {
  lastRun: null,
  runSql: "",
  tab: "results",
  expanded: new Set(["orders"]),
  history: loadHistory(),
  diff: null,
};

/* ------------------------------------------------------------------ utils */

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));

const truncate = (text, length = 160) =>
  text.length > length ? text.slice(0, length) + "…" : text;

let toastTimer;
function toast(message, isError = false) {
  const element = $("#toast");
  element.textContent = message;
  element.classList.toggle("error", isError);
  element.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.remove("show"), 2800);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "content-type": "application/json" },
    ...options,
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = await response.json();
      detail = body.detail || detail;
    } catch { /* not json */ }
    throw new Error(detail);
  }
  return response.json();
}

function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem("ql-history") || "[]").slice(0, 8);
  } catch {
    return [];
  }
}

function remember(sql) {
  state.history = [
    { sql, at: Date.now() },
    ...state.history.filter((item) => item.sql !== sql),
  ].slice(0, 8);
  try {
    localStorage.setItem("ql-history", JSON.stringify(state.history));
  } catch { /* storage full or blocked */ }
  renderRecent();
}

/* ----------------------------------------------------------------- schema */

function renderSchema(tables) {
  $("#schema").innerHTML = tables.map((table) => {
    const open = state.expanded.has(table.name);
    const columns = table.columns.map((column) => `
      <div class="col-line" data-column="${esc(column.name)}" title="Insert column name">
        <span>${esc(column.name)}</span>
        ${column.pk ? `<span class="pk">PK</span>` : ""}
        <span class="type">${esc(column.type)}</span>
      </div>`).join("");
    const indexes = table.indexes.length
      ? table.indexes.map((index) => `
          <div class="idx-line">idx <b>${esc(index.name)}</b> (${esc(index.columns.join(", "))})</div>`).join("")
      : `<div class="idx-line">no secondary indexes</div>`;

    return `
      <div class="table-item">
        <button class="table-line" data-table="${esc(table.name)}">
          <span class="chev">${open ? "▾" : "▸"}</span>
          <span>${esc(table.name)}</span>
          <span class="rows">${table.rows.toLocaleString()}</span>
        </button>
        ${open ? `<div class="columns">${columns}${indexes}</div>` : ""}
      </div>`;
  }).join("");
}

async function loadSchema() {
  const data = await api("/api/schema");
  const total = data.tables.reduce((sum, table) => sum + table.rows, 0);
  $("#db-meta").innerHTML = `
    <span><b>${esc(data.database)}</b></span>
    <span><b>${total.toLocaleString()}</b> rows</span>
    <span>sqlite <b>${esc(data.sqlite)}</b></span>`;
  renderSchema(data.tables);
}

function renderRecent() {
  if (!state.history.length) {
    $("#recent").innerHTML = `<div class="idx-line" style="padding:6px 12px">nothing yet</div>`;
    return;
  }
  $("#recent").innerHTML = state.history.map((item, index) => `
    <button data-recent="${index}" title="${esc(item.sql)}">${esc(truncate(item.sql.replace(/\s+/g, " "), 46))}</button>
  `).join("");
}

/* ---------------------------------------------------------------- results */

function csvCell(value) {
  if (value === null || value === undefined) return "";
  let text = String(value);
  // A cell starting with =, +, -, @ or | becomes a live formula when the
  // file is opened in a spreadsheet. Prefix it so it stays text.
  if (/^\s*[=+\-@|\t\r]/.test(text)) text = "'" + text;
  return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
}

function exportCsv() {
  if (!state.lastRun) {
    toast("Run a query first", true);
    return;
  }
  const { columns, rows } = state.lastRun;
  const lines = [columns.map(csvCell).join(",")];
  for (const row of rows) lines.push(row.map(csvCell).join(","));

  const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
  const link = document.createElement("a");
  link.href = url;
  link.download = `query-lens-${stamp}.csv`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
  toast(`Exported ${rows.length} rows`);
}

function renderResults(data) {
  const badge = $("#rows-badge");
  badge.textContent = data.row_count;
  if (!data.columns.length) {
    $("#panel-results").innerHTML = `<div class="empty-state">Query returned no columns.</div>`;
    return;
  }

  const head = data.columns.map((column) => `<th>${esc(column)}</th>`).join("");
  const body = data.rows.map((row) => `<tr>${row.map((value) => {
    if (value === null) return `<td class="null">NULL</td>`;
    if (typeof value === "number") return `<td class="num">${value.toLocaleString()}</td>`;
    const text = String(value);
    if (text.startsWith("base64:")) return `<td class="blob">${esc(truncate(text, 40))}</td>`;
    return `<td title="${esc(text)}">${esc(truncate(text))}</td>`;
  }).join("")}</tr>`).join("");

  $("#panel-results").innerHTML = `
    <table class="results">
      <thead><tr>${head}</tr></thead>
      <tbody>${body}</tbody>
    </table>
    ${data.truncated ? `<div class="note" style="padding:10px 14px">Showing the first ${data.row_count} rows.</div>` : ""}`;
}

/* ------------------------------------------------------------------- plan */

function renderPlan(plan) {
  const summary = plan.summary;
  const pills = [
    `<span class="pill">${summary.steps} step${summary.steps === 1 ? "" : "s"}</span>`,
    summary.full_scans
      ? `<span class="pill bad">${summary.full_scans} full scan${summary.full_scans === 1 ? "" : "s"}</span>`
      : `<span class="pill good">no full scans</span>`,
    summary.uses_index
      ? `<span class="pill good">uses an index</span>`
      : `<span class="pill bad">no index used</span>`,
    summary.has_temp_btree ? `<span class="pill bad">temp b-tree</span>` : "",
  ].join("");
  const rows = plan.flat.map((node) => `
    <div class="plan-row">
      <div class="plan-main" style="padding-left:${node.depth * 20}px">
        <span class="kind ${esc(node.kind)}">${esc(node.kind.replace("_", " "))}</span>
        <span class="plan-detail" title="${esc(node.detail)}">${esc(node.detail)}</span>
        ${node.warnings.length ? `<span class="warn-dot" title="${esc(node.warnings.join(", "))}">●</span>` : ""}
      </div>
      <div>
        <div class="bar-track"><div class="bar-fill ${esc(node.kind)}" style="width:${Math.max(2, node.share)}%"></div></div>
        <div class="bar-num">${node.share}% weight</div>
      </div>
    </div>`).join("");

  $("#panel-plan").innerHTML = `
    <div class="plan-wrap">
      <div class="plan-summary">
        ${pills}
        <button class="ghost" data-copy-plan="1" style="margin-left:auto">copy plan</button>
      </div>
      ${rows || `<div class="empty-state">The planner returned no steps.</div>`}
      <div class="note">
        SQLite does not report per-step timings, so the bars are a weight based on
        the plan shape (a full scan weighs more than a seek). The millisecond
        number above the results is the real measurement.
      </div>
    </div>`;
}

/* ----------------------------------------------------------------- advice */

function planAsText(plan) {
  return plan.flat
    .map((node) => "  ".repeat(node.depth) + node.detail + "  [" + node.share + "%]")
    .join("\n");
}

function renderAdvice(suggestions) {
  const badge = $("#advice-badge");
  badge.textContent = suggestions.length;

  if (!suggestions.length) {
    $("#panel-advice").innerHTML = `
      <div class="empty-state">
        No index suggestions for this query.<br />
        Either it already uses an index, or the filters do not leave anything
        useful to index.
      </div>`;
    return;
  }

  $("#panel-advice").innerHTML = `
    <div class="advice-wrap">
      ${suggestions.map((suggestion) => `
        <div class="advice" data-table="${esc(suggestion.table)}">
          <div class="advice-head">
            <span class="table">${esc(suggestion.table)}</span>
            <span class="conf ${esc(suggestion.confidence)}">${esc(suggestion.confidence)} confidence</span>
          </div>
          <pre>${esc(suggestion.ddl)}</pre>
          <p>${esc(suggestion.reason)}</p>
          <div class="advice-actions">
            <button data-bench="${esc(suggestion.ddl)}">Test in sandbox</button>
            <button class="ghost" data-copy="${esc(suggestion.ddl)}">copy</button>
          </div>
        </div>`).join("")}
    </div>`;
}

async function benchmark(ddl, button) {
  if (!state.runSql) return;
  const original = button.textContent;
  button.disabled = true;
  button.textContent = "Running…";

  try {
    const result = await api("/api/benchmark", {
      method: "POST",
      body: JSON.stringify({ sql: state.runSql, ddl }),
    });
    const speedup = result.speedup;
    const klass = speedup >= 1.5 ? "" : "meh";
    const label = speedup >= 1.05
      ? speedup.toFixed(1) + "× faster"
      : speedup > 0.95
        ? "no real change"
        : (1 / Math.max(speedup, 0.01)).toFixed(1) + "× slower";
    const note = result.after_plan.summary.uses_index
      ? "the new plan uses an index"
      : "the plan did not change";

    const container = button.closest(".advice");
    const existing = container.querySelector(".bench");
    if (existing) existing.remove();

    container.insertAdjacentHTML("beforeend", `
      <div class="bench">
        <span class="before">${result.before_ms} ms</span>
        <span class="arrow">→</span>
        <span class="after">${result.after_ms} ms</span>
        <span class="speedup ${klass}">${label}</span>
        <span style="color:var(--muted)">${note}</span>
      </div>`);
  } catch (error) {
    toast(`Benchmark failed: ${error.message}`, true);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
}

/* ------------------------------------------------------------ schema diff */

let schemaPanelReady = false;

async function loadCurrentDdl(side) {
  try {
    const { ddl } = await api("/api/schema/ddl");
    const target = $(`#diff-${side}`);
    if (target) target.value = ddl;
    return ddl;
  } catch (error) {
    toast(`Could not read live schema: ${error.message}`, true);
    return "";
  }
}

async function ensureSchemaPanel() {
  if (schemaPanelReady) return;
  schemaPanelReady = true;

  $("#panel-schema").innerHTML = `
    <div class="diff-wrap">
      <div class="diff-toolbar">
        <button class="primary" id="diff-compare">Compare A → B</button>
        <button class="ghost" id="diff-current-a">A = live db</button>
        <button class="ghost" id="diff-current-b">B = live db</button>
        <button class="ghost" id="diff-swap">swap</button>
        <div class="spacer"></div>
        <span class="note">empty side = live database</span>
      </div>
      <div class="diff-editors">
        <div class="diff-editor">
          <label>A · from</label>
          <textarea id="diff-a" spellcheck="false"></textarea>
        </div>
        <div class="diff-editor">
          <label>B · to</label>
          <textarea id="diff-b" spellcheck="false"></textarea>
        </div>
      </div>
      <div id="diff-output">
        <div class="empty-state">Compare two schemas to see changes and a migration script.</div>
      </div>
    </div>`;

  const ddl = await loadCurrentDdl("a");
  if (ddl) $("#diff-b").value = ddl;
}

function migrationText(result, kind) {
  const statements = result.migration[kind];
  if (!statements.length) return "-- no statements";
  return statements
    .map((statement) => `-- ${statement.note}${statement.destructive ? " (destructive)" : ""}\n${statement.sql}`)
    .join("\n\n");
}

function renderDiff(result) {
  const output = $("#diff-output");
  const changes = result.changes;
  const added = changes.added_tables.length;
  const removed = changes.removed_tables.length;
  const changed = changes.tables.length;

  const identical = added + removed + changed === 0 && result.warnings.length === 0;
  if (identical) {
    output.innerHTML = `<div class="empty-state">The two schemas are identical.</div>`;
    return;
  }

  const summary = `
    <div class="diff-summary">
      <span class="pill ${added ? "good" : ""}">+${added} table${added === 1 ? "" : "s"}</span>
      <span class="pill ${removed ? "bad" : ""}">−${removed} table${removed === 1 ? "" : "s"}</span>
      <span class="pill ${changed ? "" : "good"}">${changed} changed table${changed === 1 ? "" : "s"}</span>
      ${result.destructive_count ? `<span class="pill bad">${result.destructive_count} destructive statement${result.destructive_count === 1 ? "" : "s"}</span>` : ""}
    </div>`;

  const warnings = result.warnings.map((warning) => `<div class="diff-warning">${esc(warning)}</div>`).join("");

  const cards = changes.tables.map((table) => {
    const lines = [];
    table.added_columns.forEach((column) => {
      lines.push(`<div class="change add"><span class="tag">+</span>${esc(column.name)} ${esc(column.type)}</div>`);
    });
    table.removed_columns.forEach((name) => {
      lines.push(`<div class="change remove"><span class="tag">−</span>${esc(name)}</div>`);
    });
    table.changed_columns.forEach((column) => {
      lines.push(`<div class="change mod"><span class="tag">~</span>${esc(column.name)}: ${esc(column.differences.join(", "))}</div>`);
    });
    table.added_indexes.forEach((index) => {
      lines.push(`<div class="change add"><span class="tag">+idx</span>${esc(index.name)} (${esc(index.columns.join(", "))})</div>`);
    });
    table.removed_indexes.forEach((index) => {
      lines.push(`<div class="change remove"><span class="tag">−idx</span>${esc(index.name)} (${esc(index.columns.join(", "))})</div>`);
    });
    return `<div class="diff-card"><h5>${esc(table.name)}</h5>${lines.join("")}</div>`;
  }).join("");

  const addedTableNote = added
    ? `<div class="diff-card"><h5>new tables</h5>${changes.added_tables.map((name) => `<div class="change add">${esc(name)}</div>`).join("")}</div>`
    : "";
  const removedTableNote = removed
    ? `<div class="diff-card"><h5>dropped tables</h5>${changes.removed_tables.map((name) => `<div class="change remove">${esc(name)}</div>`).join("")}</div>`
    : "";

  const upHtml = result.migration.up.length
    ? result.migration.up.map((statement) => `<span class="${statement.destructive ? "destructive" : ""}">${esc(statement.sql)}</span>`).join("\n")
    : "-- no statements";
  const downHtml = result.migration.down.length
    ? result.migration.down.map((statement) => `<span class="${statement.destructive ? "destructive" : ""}">${esc(statement.sql)}</span>`).join("\n")
    : "-- no statements";

  output.innerHTML = `
    ${summary}
    ${warnings}
    ${removedTableNote}
    ${addedTableNote}
    ${cards}
    <div class="migrations">
      <div class="migrate">
        <h6>UP <button class="ghost" data-copy-migration="up">copy</button></h6>
        <pre>${upHtml}</pre>
      </div>
      <div class="migrate">
        <h6>DOWN <button class="ghost" data-copy-migration="down">copy</button></h6>
        <pre>${downHtml}</pre>
      </div>
    </div>`;
}

async function compareSchemas() {
  const button = $("#diff-compare");
  button.disabled = true;
  button.textContent = "Comparing…";
  try {
    const result = await api("/api/schema/diff", {
      method: "POST",
      body: JSON.stringify({
        left_sql: $("#diff-a").value,
        right_sql: $("#diff-b").value,
      }),
    });
    state.diff = result;
    renderDiff(result);
  } catch (error) {
    $("#diff-output").innerHTML = `<div class="error">${esc(error.message)}</div>`;
  } finally {
    button.disabled = false;
    button.textContent = "Compare A → B";
  }
}

/* ------------------------------------------------------------------ query */

function updateMeta(data) {
  const durationClass = data.duration_ms > 500 ? "slow" : data.duration_ms < 50 ? "fast" : "";
  $("#meta").innerHTML = `
    <span class="${durationClass}">${data.duration_ms} ms</span>
    <span>${data.row_count} row${data.row_count === 1 ? "" : "s"}${data.truncated ? "+" : ""}</span>`;
}

async function formatSql() {
  const sql = $("#sql").value.trim();
  if (!sql) {
    toast("Nothing to format", true);
    return;
  }
  const button = $("#format-btn");
  button.disabled = true;
  try {
    const result = await api("/api/format", { method: "POST", body: JSON.stringify({ sql }) });
    $("#sql").value = result.sql;
    $("#sql").focus();
    toast("Formatted");
  } catch (error) {
    toast(`Could not format: ${error.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function runQuery() {
  const sql = $("#sql").value.trim();
  if (!sql) {
    toast("Write a query first", true);
    return;
  }

  const button = $("#run-btn");
  button.disabled = true;
  button.textContent = "Running…";

  try {
    const data = await api("/api/run", {
      method: "POST",
      body: JSON.stringify({ sql }),
    });
    state.lastRun = data;
    state.runSql = sql;
    renderResults(data);
    renderPlan(data.plan);
    renderAdvice(data.suggestions);
    updateMeta(data);
    switchTab("results");
    remember(sql);
    if (data.warnings.length) toast(data.warnings[0], true);
  } catch (error) {
    $("#panel-results").innerHTML = `<div class="error">${esc(error.message)}</div>`;
    $("#panel-plan").innerHTML = "";
    $("#panel-advice").innerHTML = "";
    $("#advice-badge").textContent = "0";
    $("#rows-badge").textContent = "0";
    $("#meta").innerHTML = "";
    state.lastRun = null;
    switchTab("results");
  } finally {
    button.disabled = false;
    button.textContent = "Run";
  }
}

function switchTab(name) {
  state.tab = name;
  $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
  $$(".panel").forEach((panel) => panel.classList.toggle("active", panel.id === `panel-${name}`));
  if (name === "schema") ensureSchemaPanel();
}

/* ------------------------------------------------------------------- wire */

function insertAtCursor(text) {
  const editor = $("#sql");
  const start = editor.selectionStart;
  const end = editor.selectionEnd;
  editor.value = editor.value.slice(0, start) + text + editor.value.slice(end);
  editor.focus();
  editor.selectionStart = editor.selectionEnd = start + text.length;
}

function bind() {
  $("#examples").innerHTML = [
    `<option value="">examples…</option>`,
    ...EXAMPLES.map((example, index) => `<option value="${index}">${esc(example.label)}</option>`),
  ].join("");

  $("#examples").addEventListener("change", (event) => {
    const example = EXAMPLES[Number(event.target.value)];
    if (!example) return;
    $("#sql").value = example.sql;
    $("#sql").focus();
    event.target.value = "";
  });

  $("#run-btn").addEventListener("click", runQuery);
  $("#format-btn").addEventListener("click", formatSql);
  $("#csv-btn").addEventListener("click", exportCsv);

  $("#panel-plan").addEventListener("click", (event) => {
    if (!event.target.closest("[data-copy-plan]") || !state.lastRun) return;
    navigator.clipboard.writeText(planAsText(state.lastRun.plan))
      .then(() => toast("Plan copied"))
      .catch(() => toast("Clipboard unavailable", true));
  });

  $("#panel-results").addEventListener("dblclick", (event) => {
    const cell = event.target.closest("td");
    if (!cell) return;
    navigator.clipboard.writeText(cell.textContent)
      .then(() => toast("Cell copied"))
      .catch(() => toast("Clipboard unavailable", true));
  });

  $("#sql").addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      runQuery();
    }
    if (event.key === "Tab") {
      event.preventDefault();
      insertAtCursor("  ");
    }
  });

  $$(".tab").forEach((tab) => tab.addEventListener("click", () => switchTab(tab.dataset.tab)));

  $("#schema").addEventListener("click", (event) => {
    const column = event.target.closest("[data-column]");
    if (column) {
      insertAtCursor(column.dataset.column);
      return;
    }
    const table = event.target.closest("[data-table]");
    if (!table) return;
    const name = table.dataset.table;
    if (state.expanded.has(name)) state.expanded.delete(name);
    else state.expanded.add(name);
    loadSchema().catch((error) => toast(error.message, true));
  });

  $("#recent").addEventListener("click", (event) => {
    const button = event.target.closest("[data-recent]");
    if (!button) return;
    $("#sql").value = state.history[Number(button.dataset.recent)].sql;
    $("#sql").focus();
  });

  $("#panel-advice").addEventListener("click", (event) => {
    const bench = event.target.closest("[data-bench]");
    if (bench) {
      benchmark(bench.dataset.bench, bench);
      return;
    }
    const copy = event.target.closest("[data-copy]");
    if (copy) {
      navigator.clipboard.writeText(copy.dataset.copy)
        .then(() => toast("Copied"))
        .catch(() => toast("Clipboard unavailable", true));
    }
  });

  $("#panel-schema").addEventListener("click", (event) => {
    if (event.target.closest("#diff-compare")) {
      compareSchemas();
      return;
    }
    const currentA = event.target.closest("#diff-current-a");
    const currentB = event.target.closest("#diff-current-b");
    if (currentA || currentB) {
      const side = currentA ? "a" : "b";
      loadCurrentDdl(side).then(() => toast(`Loaded live schema into ${side.toUpperCase()}`));
      return;
    }
    if (event.target.closest("#diff-swap")) {
      const a = $("#diff-a").value;
      $("#diff-a").value = $("#diff-b").value;
      $("#diff-b").value = a;
      return;
    }
    const copy = event.target.closest("[data-copy-migration]");
    if (copy && state.diff) {
      const text = migrationText(state.diff, copy.dataset.copyMigration);
      navigator.clipboard.writeText(text)
        .then(() => toast("Migration copied"))
        .catch(() => toast("Clipboard unavailable", true));
    }
  });

  $("#refresh-btn").addEventListener("click", () => {
    loadSchema().then(() => toast("Schema reloaded")).catch((error) => toast(error.message, true));
  });

  $("#reset-btn").addEventListener("click", async () => {
    if (!confirm("Rebuild the demo database? This regenerates every row.")) return;
    const button = $("#reset-btn");
    button.disabled = true;
    try {
      await api("/api/reset", { method: "POST" });
      await loadSchema();
      toast("Demo database rebuilt");
    } catch (error) {
      toast(`Reset failed: ${error.message}`, true);
    } finally {
      button.disabled = false;
    }
  });
}

async function boot() {
  bind();
  renderRecent();

  const saved = localStorage.getItem("ql-last-sql");
  $("#sql").value = saved || EXAMPLES[0].sql;

  if (saved) {
    $("#panel-results").innerHTML = `
      <div class="empty-state">
        Press <code>Run</code> or <code>Ctrl+Enter</code> to execute the query.
      </div>`;
  } else {
    $("#panel-results").innerHTML = `
      <div class="empty-state">
        Start with an example from the dropdown, or click a column in the schema
        to insert its name.<br />
        <code>Ctrl+Enter</code> runs the editor.
      </div>`;
  }

  try {
    await loadSchema();
  } catch (error) {
    toast(`Could not load schema: ${error.message}`, true);
  }
}

$("#sql").addEventListener("input", () => {
  try {
    localStorage.setItem("ql-last-sql", $("#sql").value);
  } catch { /* ignore */ }
});

boot();
