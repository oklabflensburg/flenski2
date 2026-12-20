/* Flenski – Chat-Frontend (Logik) */

const form = document.getElementById("chat-form");
const input = document.getElementById("input");
const sendBtn = document.getElementById("send-btn");
const messagesEl = document.getElementById("messages");
const suggestionsEl = document.getElementById("suggestions");
const languageEl = document.getElementById("language");

// --- Antwortsprache (vom Backend übersetzt) ---

const LANGUAGE_KEY = "flenski.language";

function currentLanguage() {
  return languageEl?.value || "de";
}

if (languageEl) {
  // Wahl merken (localStorage) und bei künftigen Besuchen wiederherstellen
  const saved = localStorage.getItem(LANGUAGE_KEY);
  if (saved && [...languageEl.options].some((o) => o.value === saved)) {
    languageEl.value = saved;
  }
  languageEl.addEventListener("change", () => {
    localStorage.setItem(LANGUAGE_KEY, currentLanguage());
  });
}

// --- Markdown-Rendering (Antworten des Modells sind Markdown) ---

function escapeHtml(text) {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderInline(text) {
  return text
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,
             '<a href="$2" target="_blank" rel="noopener">$1</a>');
}

function renderMarkdown(markdown) {
  const lines = escapeHtml(markdown).split("\n");
  let html = "";
  let listType = null;          // null | "ul" | "ol"
  let paragraph = [];

  const flushParagraph = () => {
    if (paragraph.length > 0) {
      html += `<p>${renderInline(paragraph.join("<br>"))}</p>`;
      paragraph = [];
    }
  };
  const closeList = () => {
    if (listType) { html += `</${listType}>`; listType = null; }
  };

  for (const raw of lines) {
    const line = raw.trimEnd();
    if (/^\s*$/.test(line)) { flushParagraph(); closeList(); continue; }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flushParagraph(); closeList();
      const level = Math.min(heading[1].length + 1, 6);
      html += `<h${level}>${renderInline(heading[2])}</h${level}>`;
      continue;
    }

    if (/^\s*\\?(-{3,}|\*{3,}|_{3,})$/.test(line)) {
      flushParagraph(); closeList();
      html += "<hr />";
      continue;
    }

    const ulItem = line.match(/^\s*[-*+]\s+(.*)$/);
    if (ulItem) {
      flushParagraph();
      if (listType !== "ul") { closeList(); html += "<ul>"; listType = "ul"; }
      html += `<li>${renderInline(ulItem[1])}</li>`;
      continue;
    }

    const olItem = line.match(/^\s*\d+\.\s+(.*)$/);
    if (olItem) {
      flushParagraph();
      if (listType !== "ol") { closeList(); html += "<ol>"; listType = "ol"; }
      html += `<li>${renderInline(olItem[1])}</li>`;
      continue;
    }

    paragraph.push(line);
  }
  flushParagraph();
  closeList();
  return html;
}

// --- Chat-Verlauf ---
// Der Verlauf bleibt im Browser (rohes Markdown); das Backend ist zustandslos.
const history = [];

function addMessage(role, text, { error = false } = {}) {
  const el = document.createElement("div");
  el.className = `msg ${role}${error ? " error" : ""}`;
  if (role === "assistant") {
    el.innerHTML = renderMarkdown(text);
  } else {
    el.textContent = text; // Benutzereingaben nie als HTML interpretieren
  }
  messagesEl.appendChild(el);
  return el;
}

function addTyping() {
  const el = document.createElement("div");
  el.className = "msg assistant typing";
  el.textContent = "Flenski recherchiert";
  messagesEl.appendChild(el);
  scrollDown();
  return el;
}

// --- Recherchetransparenz: welche Suchen das Modell ausgeführt hat ---

const MODE_LABELS = { hybrid: "Hybrid", lexical: "Lexikalisch", semantic: "Semantisch" };
const TYPE_LABELS = {
  "session package": "Sitzungspaket", invitation: "Einladung", agenda: "Tagesordnung",
  minutes: "Niederschrift", protocol: "Protokoll", "resolution text": "Beschlusstext",
  "resolution draft": "Beschlussvorlage", motion: "Vorlage/Antrag", "info text": "Infotext",
  "objection note": "Einwandvermerk", announcement: "Bekanntmachung",
  supplement: "Ergänzung", amendment: "Nachtrag", other: "Sonstiges",
};

function asList(value) {
  if (!value) return [];
  return Array.isArray(value) ? value : [value];
}

function createSearchesBox() {
  const wrap = document.createElement("details");
  wrap.className = "searches";
  wrap.open = true; // während der Recherche offen, danach eingeklappt
  const summary = document.createElement("summary");
  wrap.appendChild(summary);
  messagesEl.appendChild(wrap);
  updateSearchesSummary(wrap, 0);
  return wrap;
}

function updateSearchesSummary(wrap, count) {
  wrap.querySelector("summary").textContent =
      `🔍 Recherche: ${count} ` + (count === 1 ? "Suchanfrage" : "Suchanfragen");
}

function appendSearchItem(wrap, s) {
  const item = document.createElement("div");
  item.className = "search-item";

  const parts = [];
  parts.push(`<b>Suche:</b> „${escapeHtml(s.query || "")}“`);
  parts.push(`Modus: ${MODE_LABELS[s.mode] || s.mode || "Hybrid"}`);

  const committees = asList(s.committee);
  if (committees.length > 0) {
    parts.push(`Gremium: ${committees.map(escapeHtml).join(", ")}`);
  }
  const types = asList(s.doc_type);
  if (types.length > 0) {
    parts.push(`Dokumenttyp: ${types.map((t) => escapeHtml(TYPE_LABELS[t] || t)).join(", ")}`);
  }
  if (s.date_from || s.date_to) {
    parts.push(`Zeitraum: ${s.date_from || "Anfang"} – ${s.date_to || "heute"}`);
  }
  if (s.recency_boost) {
    parts.push(`Aktualitätsboost: ${Math.round(s.recency_boost * 100)} %`);
  }
  if (s.result_count !== undefined) {
    parts.push(`${s.result_count} Treffer`);
  }

  item.innerHTML = parts.join(" · ");
  wrap.appendChild(item);
}

function addSources(sources) {
  if (!sources || sources.length === 0) return;
  const wrap = document.createElement("div");
  wrap.className = "sources";

  const title = document.createElement("p");
  title.className = "sources-title";
  title.textContent = "Quellen:";
  wrap.appendChild(title);

  for (const source of sources) {
    const chip = document.createElement("a");
    chip.className = "source-chip";
    chip.href = source.url;
    chip.target = "_blank";
    chip.rel = "noopener";
    chip.title = `${source.type || ""} · ${source.committee || ""} ${source.meeting_date || ""}`.trim();

    const icon = document.createElement("span");
    icon.textContent = "📄";
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = source.title || source.url;
    chip.append(icon, name);
    wrap.appendChild(chip);
  }
  messagesEl.appendChild(wrap);
}

function scrollDown() {
  document.querySelector("main").scrollTop = 1e9;
}

async function ask(question) {
  if (!question.trim()) return;
  suggestionsEl.remove?.();

  history.push({ role: "user", content: question });
  addMessage("user", question);
  input.value = "";
  sendBtn.disabled = true;
  input.disabled = true;

  const typing = addTyping();
  let msgEl = null;        // Antwort-Nachricht (wird beim ersten Token angelegt)
  let searchesEl = null;   // Live-Recherchebox (beim ersten Suchereignis)
  let answer = "";
  let done = false;

  const ensureAnswerEl = () => {
    if (!msgEl) {
      typing.remove();
      msgEl = document.createElement("div");
      msgEl.className = "msg assistant";
      // Arabisch ist Rechtsläufig — die Antwort rechts ausrichten
      if (currentLanguage() === "ar") msgEl.dir = "rtl";
      messagesEl.appendChild(msgEl);
    }
    return msgEl;
  };
  const ensureSearchesEl = () => {
    if (!searchesEl) {
      typing.remove();
      searchesEl = createSearchesBox();
    }
    return searchesEl;
  };

  const handleEvent = (ev) => {
    if (ev.type === "search") {
      const wrap = ensureSearchesEl();
      appendSearchItem(wrap, ev);
      updateSearchesSummary(wrap, wrap.querySelectorAll(".search-item").length);
      scrollDown();
    } else if (ev.type === "delta") {
      answer += ev.text;
      ensureAnswerEl().innerHTML = renderMarkdown(answer);
      scrollDown();
    } else if (ev.type === "done") {
      if (!answer) answer = "(keine Antwort)";
      ensureAnswerEl().innerHTML = renderMarkdown(answer);
      if (searchesEl) searchesEl.open = false;
      history.push({ role: "assistant", content: answer });
      addSources(ev.sources);
      done = true;
    } else if (ev.type === "error") {
      throw new Error(ev.detail || "Unbekannter Fehler");
    }
  };

  try {
    const response = await fetch("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // Nur die letzten 12 Nachrichten senden — mehr Nutzt das Backend eh
      // nicht (MAX_HISTORY), und die Liste ist serverseitig auf 30 begrenzt.
      body: JSON.stringify({
        messages: history.slice(-12),
        language: currentLanguage(),
      }),
    });

    if (!response.ok || !response.body) {
      // Fehler vor Stream-Beginn (z. B. fehlender API-Key) kommt als JSON
      const text = await response.text();
      let detail = `HTTP ${response.status}`;
      try {
        detail = JSON.parse(text).detail || detail;
      } catch {
        if (text) detail = text.slice(0, 200);
      }
      throw new Error(detail);
    }

    // NDJSON-Stream: zeilenweise JSON-Ereignisse lesen
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { done: streamEnded, value } = await reader.read();
      if (streamEnded) break;
      buffer += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, nl).trim();
        buffer = buffer.slice(nl + 1);
        if (!line) continue;
        let ev = null;
        try {
          ev = JSON.parse(line);
        } catch {
          // unvollständige/ungültige Zeile — ignorieren
        }
        if (ev) handleEvent(ev);
      }
    }
    if (!done) throw new Error("Die Verbindung wurde vorzeitig getrennt.");
  } catch (err) {
    // Teilantworten verwerfen — im Verlauf landet nur eine vollständige Antwort
    msgEl?.remove();
    searchesEl?.remove();
    addMessage("assistant",
        `Entschuldigung, da ist etwas schiefgelaufen: ${err.message}`, { error: true });
    history.pop(); // Fehlgeschlagene Anfrage nicht im Verlauf behalten
  } finally {
    typing.remove();
    sendBtn.disabled = false;
    input.disabled = false;
    input.focus();
    scrollDown();
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  ask(input.value);
});

for (const button of document.querySelectorAll(".suggestion")) {
  button.addEventListener("click", () => ask(button.dataset.q));
}
