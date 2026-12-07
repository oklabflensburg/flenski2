/* Ratsinfo Flensburg – Statistik-Dashboard.
   Lädt GET /stats und GET /stats/queries und rendert Index-, Pipeline-
   und Anfrage-Statistiken (Anfragetabelle mit Pagination). */

"use strict";

const REFRESH_MS = 15000;

const $ = (id) => document.getElementById(id);
const nf = new Intl.NumberFormat("de-DE");

function fmtNum(value) {
  return value === null || value === undefined ? "–" : nf.format(value);
}

function fmtDuration(ms) {
  if (ms === null || ms === undefined) return "–";
  return ms < 1000 ? `${nf.format(ms)} ms` : `${nf.format(Math.round(ms / 100) / 10)} s`;
}

function fmtDateTime(iso) {
  if (!iso) return "–";
  const date = new Date(iso);
  return isNaN(date) ? "–" : date.toLocaleString("de-DE", {
    dateStyle: "short", timeStyle: "medium",
  });
}

function fmtDate(iso) {
  if (!iso) return "–";
  const date = new Date(iso);
  return isNaN(date) ? "–" : date.toLocaleDateString("de-DE", {
    day: "2-digit", month: "2-digit", year: "numeric",
  });
}

function fmtMonth(month) { // "2026-03" -> "Mär 2026"
  const date = new Date(`${month}-01T00:00:00`);
  return isNaN(date) ? month : date.toLocaleDateString("de-DE", {
    month: "short", year: "2-digit",
  });
}

function setText(id, text) {
  const el = $(id);
  if (el) el.textContent = text;
}

function tdNum(value) {
  const el = document.createElement("td");
  el.className = "num";
  el.textContent = fmtNum(value || 0);
  return el;
}

/* --- Bar chart: columns with one bar (searches) or two bars per day --- */
function renderChart(id, columns, { twoBars = false } = {}) {
  const chart = $(id);
  chart.textContent = "";
  if (!columns.length) {
    chart.innerHTML = '<div class="col"><div class="tick">Keine Daten</div></div>';
    return;
  }
  const max = Math.max(...columns.map((c) =>
    twoBars ? Math.max(c.values[0], c.values[1] || 0) : c.value), 1);
  for (const col of columns) {
    const colEl = document.createElement("div");
    colEl.className = "col";
    const bars = document.createElement("div");
    bars.className = "bars";
    const mkBar = (value, extraClass) => {
      const bar = document.createElement("div");
      bar.className = `bar${extraClass ? " " + extraClass : ""}`;
      bar.style.height = `${Math.round((value / max) * 100)}%`;
      bar.title = `${col.title}: ${nf.format(value)}`;
      return bar;
    };
    if (twoBars) {
      bars.append(mkBar(col.values[0]), mkBar(col.values[1] || 0, "chat"));
    } else {
      bars.append(mkBar(col.value));
    }
    const tick = document.createElement("div");
    tick.className = "tick";
    tick.textContent = col.label;
    colEl.append(bars, tick);
    chart.append(colEl);
  }
}

function renderDistTable(id, counts) {
  const tbody = $(id).querySelector("tbody");
  tbody.textContent = "";
  const entries = Object.entries(counts || {});
  if (!entries.length) {
    tbody.innerHTML = '<tr><td class="empty">Keine Daten</td></tr>';
    return;
  }
  for (const [name, count] of entries) {
    const row = document.createElement("tr");
    const nameTd = document.createElement("td");
    nameTd.textContent = name;
    const countTd = document.createElement("td");
    countTd.className = "num";
    countTd.textContent = nf.format(count);
    row.append(nameTd, countTd);
    tbody.append(row);
  }
}

function renderRequests(requests) {
  const search = requests.search || {};
  const chat = requests.chat || {};

  setText("stat-search-total", fmtNum(search.total));
  setText("stat-search-meta", `letzte 24 h: ${fmtNum(search.last_24h)}` +
    ` · Ø ${fmtDuration(search.avg_ms)} · Fehler: ${fmtNum(search.errors)}`);
  setText("stat-chat-total", fmtNum(chat.total));
  setText("stat-chat-meta", `letzte 24 h: ${fmtNum(chat.last_24h)}` +
    ` · Ø ${fmtDuration(chat.avg_ms)} · Fehler: ${fmtNum(chat.errors)}`);

  // Token usage (Mistral)
  setText("stat-chat-tokens", fmtNum(chat.tokens_total));
  setText("stat-chat-tokens-meta", `Eingabe: ${fmtNum(chat.tokens_prompt)}` +
    ` · Ausgabe: ${fmtNum(chat.tokens_completion)}`);
  setText("stat-search-tokens", fmtNum(search.tokens_total));
  setText("stat-search-tokens-meta",
    `Embedding der Suchanfragen · Ø ${fmtNum(search.total ? Math.round(search.tokens_total / search.total) : 0)} / Anfrage`);

  renderChart("chart-days", (requests.per_day || []).map((day) => ({
    label: new Date(`${day.day}T00:00:00`).toLocaleDateString("de-DE", {
      day: "2-digit", month: "2-digit",
    }),
    title: new Date(`${day.day}T00:00:00`).toLocaleDateString("de-DE", {
      weekday: "short", day: "2-digit", month: "2-digit", year: "numeric",
    }),
    values: [day.search, day.chat],
  })), { twoBars: true });
}

/* --- Paginated request table: all tracked queries, not just the latest --- */
const queriesState = { page: 1, perPage: 25, pages: 1 };

function requestRow(req) {
  const td = (value, className) => {
    const el = document.createElement("td");
    el.textContent = value;
    if (className) el.className = className;
    return el;
  };
  const chipTd = (text, cls) => {
    const el = document.createElement("td");
    const chip = document.createElement("span");
    chip.className = `chip ${cls}`;
    chip.textContent = text;
    el.append(chip);
    return el;
  };
  const isChat = req.kind === "chat";
  const isSearch = req.kind === "search";
  const ok = req.status !== null && req.status !== undefined && req.status < 400;
  const results = req.results === null || req.results === undefined
    ? "–"
    : (isChat ? `${nf.format(req.results)} Suchen` : nf.format(req.results));
  const tokens = (req.tokens_prompt || 0) + (req.tokens_completion || 0);
  const tokensTd = td(tokens ? nf.format(tokens) : "–", "num");
  if (tokens) {
    tokensTd.title = `Eingabe: ${nf.format(req.tokens_prompt || 0)}` +
      ` · Ausgabe: ${nf.format(req.tokens_completion || 0)}`;
  }
  const typeChip = isChat ? ["Chat", "chat"]
    : isSearch ? ["Suche", "search"] : ["Ingest", "ingest"];
  const row = document.createElement("tr");
  row.append(
    td(fmtDateTime(req.ts)),
    chipTd(typeChip[0], typeChip[1]),
    td(isChat ? "Chat" : isSearch ? (req.client === "web" ? "Web-UI" : "MCP") : "Ingest"),
    td(isSearch ? `${req.query || "–"}${req.mode ? ` (${req.mode})` : ""}` : (req.query || "–")),
    td(results, "num"),
    tokensTd,
    td(fmtDuration(req.duration_ms), "num"),
    chipTd(String(req.status ?? "–"), ok ? "ok" : "err"),
  );
  return row;
}

function renderPager(data) {
  const { total, page, pages, per_page } = data;
  $("pager-info").textContent = total
    ? `Seite ${nf.format(page)} von ${nf.format(pages)} · ${nf.format(total)} Anfragen`
    : "Keine Anfragen erfasst";
  $("pager-first").disabled = page <= 1;
  $("pager-prev").disabled = page <= 1;
  $("pager-next").disabled = page >= pages;
}

async function loadQueries() {
  try {
    const params = new URLSearchParams({
      page: queriesState.page, per_page: queriesState.perPage,
    });
    const response = await fetch(`stats/queries?${params}`,
      { headers: { "Accept": "application/json" } });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    // Entries are pruned after 90 days: clamp the page if it shrank away
    if (data.page > data.pages) {
      queriesState.page = data.pages;
      return loadQueries();
    }
    queriesState.page = data.page;
    queriesState.pages = data.pages;
    const tbody = $("recent-rows");
    tbody.textContent = "";
    if (!data.requests.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty">Noch keine Anfragen erfasst.</td></tr>';
    }
    for (const req of data.requests) tbody.append(requestRow(req));
    renderPager(data);
  } catch (err) {
    $("pager-info").textContent = "Anfragen nicht verfügbar";
  }
}

function goToPage(page) {
  queriesState.page = Math.min(Math.max(page, 1), queriesState.pages || 1);
  loadQueries();
}

$("pager-first").addEventListener("click", () => goToPage(1));
$("pager-prev").addEventListener("click", () => goToPage(queriesState.page - 1));
$("pager-next").addEventListener("click", () => goToPage(queriesState.page + 1));
$("pager-perpage").addEventListener("change", (event) => {
  queriesState.perPage = Number(event.target.value);
  queriesState.page = 1;
  loadQueries();
});

function render(data) {
  const index = data.index || {};
  const pipeline = data.pipeline || {};
  const qdrant = index.qdrant || {};

  setText("stat-documents", fmtNum(index.documents));
  setText("stat-meetings", index.meetings
    ? `aus ${nf.format(index.meetings)} Sitzungen` : "");
  setText("stat-chunks", fmtNum(index.chunks));
  setText("stat-points", qdrant.status === "up"
    ? `Qdrant: ${fmtNum(qdrant.points_count)} Punkte live`
    : `Qdrant nicht erreichbar${qdrant.error ? ` (${qdrant.error})` : ""}`);
  setText("stat-period", index.period
    ? `${fmtDate(index.period.from)} – ${fmtDate(index.period.to)}` : "–");
  setText("stat-last-ingest", fmtDateTime(index.last_ingest));

  renderChart("chart-months", (index.by_month || []).map((entry) => ({
    label: fmtMonth(entry.month),
    title: fmtMonth(entry.month),
    value: entry.documents,
  })));

  setText("stat-scraped", fmtNum(pipeline.documents_scraped));
  setText("stat-scrape-meta", pipeline.scraped_at
    ? `Stand: ${fmtDateTime(pipeline.scraped_at)}` +
      (pipeline.scrape_period
        ? ` · Zeitraum: ${fmtDate(pipeline.scrape_period.start)} – ${fmtDate(pipeline.scrape_period.end)}`
        : "")
    : "");
  setText("stat-pdfs", fmtNum(pipeline.pdfs_cached));
  setText("stat-downloaded-pending", fmtNum(pipeline.downloaded_pending));
  setText("stat-downloaded-pending-meta",
    `von ${fmtNum(pipeline.downloaded)} heruntergeladenen Dokumenten`);
  setText("stat-pending", fmtNum(pipeline.pending));
  setText("stat-notext", fmtNum(pipeline.no_text));

  const requests = data.requests || {};
  const ingest = requests.ingest || {};
  setText("stat-ingest-tokens", fmtNum(ingest.tokens_total));
  setText("stat-ingest-meta", ingest.total
    ? `Mistral-Embeddings · ${fmtNum(ingest.total)} Ingest-Lauf/Läufe`
    : "Mistral-Embeddings (noch kein Lauf erfasst)");

  // Token usage (Mistral): grand total across chat, search and ingest
  const tokenTotal = requests.total || {};
  const searchTokens = (requests.search || {}).tokens_total || 0;
  const chatTokens = (requests.chat || {}).tokens_total || 0;
  setText("stat-tokens-total", fmtNum(tokenTotal.tokens_total));
  setText("stat-tokens-meta",
    `Chat: ${fmtNum(chatTokens)} · Suche: ${fmtNum(searchTokens)}` +
    ` · Ingest: ${fmtNum(ingest.tokens_total || 0)}`);

  // Tokens per category (chat, search, ingest) with prompt/completion split
  const tokenRows = $("token-category-rows");
  tokenRows.textContent = "";
  const categories = [
    ["Chat (Mistral)", requests.chat],
    ["Suche (Embeddings)", requests.search],
    ["Ingest (Embeddings)", requests.ingest],
  ];
  for (const [name, block] of categories) {
    const b = block || {};
    const row = document.createElement("tr");
    const nameTd = document.createElement("td");
    nameTd.textContent = name;
    row.append(
      nameTd,
      tdNum(b.tokens_prompt),
      tdNum(b.tokens_completion),
      tdNum((b.tokens_prompt || 0) + (b.tokens_completion || 0)),
    );
    tokenRows.append(row);
  }
  const sumRow = document.createElement("tr");
  sumRow.className = "total-row";
  const sumName = document.createElement("td");
  sumName.textContent = "Gesamt";
  sumRow.append(
    sumName,
    tdNum(tokenTotal.tokens_prompt),
    tdNum(tokenTotal.tokens_completion),
    tdNum(tokenTotal.tokens_total),
  );
  tokenRows.append(sumRow);

  renderRequests(requests);
  renderDistTable("dist-types", index.by_type);
  renderDistTable("dist-committees", index.by_committee);

  setText("generated", `Stand: ${fmtDateTime(data.generated_at)}`);
  $("connection").textContent = "";
  $("connection").classList.remove("error");
}

async function refresh() {
  try {
    const response = await fetch("stats", { headers: { "Accept": "application/json" } });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
    $("connection").textContent = "";
    $("connection").classList.remove("error");
  } catch (err) {
    const conn = $("connection");
    conn.textContent = "Statistik nicht erreichbar";
    conn.classList.add("error");
  }
  loadQueries();  // keep the current page of the request table up to date
}

$("refresh").addEventListener("click", refresh);
setInterval(() => { if ($("auto").checked) refresh(); }, REFRESH_MS);
refresh();
