/* Ratsinfo Flensburg – Such-Frontend (Logik) */

// API-Basis-URL: standardmäßig same-origin (der Web-Container proxyt
// /search selbst an den API-Container); optional per ?api=... überschreiben.
const API_URL = new URLSearchParams(location.search).get("api") || "";

// Anzeigename (deutsch) für die Dokumenttypen aus dem API-Payload
const DOC_TYPES = [
  { value: "session package", label: "Sitzungspaket" },
  { value: "invitation", label: "Einladung" },
  { value: "agenda", label: "Tagesordnung" },
  { value: "minutes", label: "Niederschrift" },
  { value: "protocol", label: "Protokoll" },
  { value: "resolution text", label: "Beschlusstext" },
  { value: "resolution draft", label: "Beschlussvorlage" },
  { value: "motion", label: "Vorlage/Antrag" },
  { value: "info text", label: "Infotext" },
  { value: "objection note", label: "Einwandvermerk" },
  { value: "announcement", label: "Bekanntmachung" },
  { value: "supplement", label: "Ergänzung" },
  { value: "amendment", label: "Nachtrag" },
  { value: "other", label: "Sonstiges" },
];

const form = document.getElementById("search-form");
const queryInput = document.getElementById("query");
const searchBtn = document.getElementById("search-btn");
const statusEl = document.getElementById("status");
const resultsEl = document.getElementById("results");

const boostEnabled = document.getElementById("boost-enabled");
const boostStrength = document.getElementById("boost-strength");
const boostStrengthLabel = document.getElementById("boost-strength-label");
const boostOutput = document.getElementById("boost-output");

/* ---------- Filter-UI ---------- */

function selectedCheckboxes(containerId) {
  return [...document.querySelectorAll(`#${containerId} input:checked`)]
    .map((input) => input.value);
}

function selectedCount(containerId) {
  return document.querySelectorAll(`#${containerId} input:checked`).length;
}

function updateCommitteeCount() {
  const count = selectedCount("committee-list");
  const el = document.getElementById("committee-count");
  el.textContent = count > 0 ? `(${count})` : "";
}

function buildCommitteeList(committees) {
  const list = document.getElementById("committee-list");
  const search = document.getElementById("committee-search");
  list.replaceChildren();

  const searchInput = document.createElement("input");
  searchInput.type = "search";

  for (const committee of committees) {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = committee;
    input.addEventListener("change", updateCommitteeCount);
    label.append(input, document.createTextNode(committee));
    list.appendChild(label);
  }

  // Gremium-Liste live filtern
  search.addEventListener("input", () => {
    const term = search.value.trim().toLowerCase();
    for (const label of list.children) {
      label.hidden = term !== "" && !label.textContent.toLowerCase().includes(term);
    }
  });
}

function buildTypeChips() {
  const grid = document.getElementById("type-chips");
  for (const { value, label } of DOC_TYPES) {
    const labelEl = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = value;
    labelEl.append(input, document.createTextNode(label));
    grid.appendChild(labelEl);
  }
}

function initBoostControls() {
  boostEnabled.addEventListener("change", () => {
    boostStrengthLabel.hidden = !boostEnabled.checked;
  });
  boostStrength.addEventListener("input", () => {
    boostOutput.textContent = `${boostStrength.value} %`;
  });
}

function initFilters() {
  buildTypeChips();
  initBoostControls();

  // Bekannte Gremien einmalig abrufen (Vorschläge für die Filterauswahl)
  fetch(`${API_URL}/search`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ query: "Sitzung", limit: 100, mode: "lexical" }),
  })
    .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
    .then((data) => {
      const committees = new Set();
      for (const hit of data.results) {
        for (const ctx of hit.found_in || []) {
          if (ctx.committee) committees.add(ctx.committee);
        }
      }
      buildCommitteeList([...committees].sort());
    })
    .catch(() => {}); // ohne API bleibt die Gremiumsliste leer
}

/* ---------- Anzeige ---------- */

function showStatus(text, isError = false) {
  statusEl.hidden = false;
  statusEl.textContent = text;
  statusEl.classList.toggle("error", isError);
}

function hideStatus() {
  statusEl.hidden = true;
}

const TYPE_LABELS = Object.fromEntries(DOC_TYPES.map((t) => [t.value, t.label]));

function resultCard(hit) {
  const card = document.createElement("article");
  card.className = "result-card";

  // Kopf: Titel (verlinkt auf das PDF) + Bewertung
  const head = document.createElement("div");
  head.className = "result-head";

  const title = document.createElement("h3");
  title.className = "result-title";
  const link = document.createElement("a");
  link.href = hit.document_url || "#";
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = hit.title || hit.filename || "Ohne Titel";
  title.appendChild(link);

  const score = document.createElement("span");
  score.className = "score";
  if (hit.base_score !== undefined && hit.base_score !== hit.score) {
    score.innerHTML = `${hit.score.toFixed(3)} <span class="base">(${hit.base_score.toFixed(3)})</span>`;
    score.title = "Bewertung nach Aktualitäts-Gewichtung (ursprüngliche Bewertung in Klammern)";
  } else {
    score.textContent = hit.score.toFixed ? hit.score.toFixed(3) : hit.score;
  }

  head.append(title, score);
  card.appendChild(head);

  // Metadaten: Typ, Gremien mit Datum
  const meta = document.createElement("div");
  meta.className = "result-meta";

  const badge = (text) => {
    const span = document.createElement("span");
    span.className = "badge";
    span.textContent = text;
    meta.appendChild(span);
  };

  if (hit.type) badge(TYPE_LABELS[hit.type] || hit.type);
  const seen = new Set();
  for (const ctx of hit.found_in || []) {
    if (ctx.committee && !seen.has(ctx.committee)) {
      seen.add(ctx.committee);
      badge(`${ctx.committee} · ${ctx.meeting_date || "?"}`);
    }
  }
  if (meta.childElementCount > 0) card.appendChild(meta);

  // Textausschnitt (zum Aufklappen anklicken)
  const text = document.createElement("p");
  text.className = "result-text";
  text.textContent = hit.text || "";
  text.title = "Zum Aufklappen anklicken";
  text.addEventListener("click", () => text.classList.toggle("expandable"));
  card.appendChild(text);

  return card;
}

/* ---------- Suche ---------- */

async function runSearch(event) {
  event.preventDefault();
  const query = queryInput.value.trim();
  if (!query) return;

  const committees = selectedCheckboxes("committee-list");
  const types = selectedCheckboxes("type-chips");
  const dateFrom = document.getElementById("f-date-from").value;
  const dateTo = document.getElementById("f-date-to").value;

  const body = {
    query,
    limit: Number(document.getElementById("limit").value),
    mode: form.querySelector("input[name=mode]:checked").value,
    recency_boost: boostEnabled.checked ? Number(boostStrength.value) / 100 : 0,
  };

  const filters = {};
  if (committees.length > 0) filters.committee = committees;
  if (types.length > 0) filters.type = types;
  if (dateFrom) filters.date_from = dateFrom;
  if (dateTo) filters.date_to = dateTo;
  if (Object.keys(filters).length > 0) body.filters = filters;

  searchBtn.disabled = true;
  resultsEl.replaceChildren();
  const modeLabels = { hybrid: "hybrid", lexical: "lexikalisch", semantic: "semantisch" };
  showStatus(`Suche läuft (${modeLabels[body.mode]}) …`);

  try {
    const response = await fetch(`${API_URL}/search`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json();

    if (!response.ok) {
      showStatus(data.detail || `Suche fehlgeschlagen (HTTP ${response.status})`, true);
      return;
    }

    hideStatus();
    if (data.count === 0) {
      const empty = document.createElement("p");
      empty.className = "no-results";
      empty.textContent = "Keine Dokumente gefunden. Suche oder Filter anpassen.";
      resultsEl.appendChild(empty);
      return;
    }

    // Transparenz: die tatsächlich ausgeführte Suche zusammenfassen
    const parts = [`Suche: „${data.query}“`, `Modus: ${modeLabels[data.mode] || data.mode}`];
    const filters = data.filters || {};
    const committees = filters.committee ? (Array.isArray(filters.committee) ? filters.committee : [filters.committee]) : [];
    const types = filters.type ? (Array.isArray(filters.type) ? filters.type : [filters.type]) : [];
    if (committees.length > 0) parts.push(`Gremien: ${committees.join(", ")}`);
    if (types.length > 0) parts.push(`Typen: ${types.join(", ")}`);
    if (filters.date_from || filters.date_to) {
      parts.push(`Zeitraum: ${filters.date_from || "Anfang"} – ${filters.date_to || "heute"}`);
    }
    if (data.recency_boost > 0) {
      parts.push(`Aktualitätsboost: ${Math.round(data.recency_boost * 100)} %`);
    }
    parts.push(`${data.count} Treffer`);
    showStatus(parts.join(" · "));

    for (const hit of data.results) {
      resultsEl.appendChild(resultCard(hit));
    }
  } catch (err) {
    showStatus(`Die Such-API ist nicht erreichbar: ${err.message}`, true);
  } finally {
    searchBtn.disabled = false;
  }
}

document.getElementById("api-docs-link").href = `${API_URL}/docs`;
form.addEventListener("submit", runSearch);
initFilters();
