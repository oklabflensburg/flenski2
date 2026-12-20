"""
RSS digest pipeline of the API: the LLM work behind POST /digest.

All Mistral requests of the digest pipeline live here — the API is the
only service that talks to the chat model for digests. The cron job
(scripts/generate_rss.py, run via the `rss` compose service) is a thin
HTTP client of POST /digest and only renders and writes files.

The pipeline, per requested period and languages:
  1. Research (German): the chat model researches the time window with
     the `search` tool — the same search POST /search exposes, executed
     in-process via SearchService (no MCP subprocess needed) — and
     returns a structured digest (Mistral structured output).
  2. Translation: for every language other than German the researched
     digest is translated by the model (same structured schema);
     identity fields (dates, source URLs, committee names, list
     structure) are restored from the German original afterwards, so
     every language reports the same facts.

This module is self-contained on purpose: the API image does not
include the chat package, so the prompts and tool schemas are defined
here (mirroring chat/rag.py, which keeps its own copy for the
interactive chat).
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from mistralai.client import Mistral
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .schemas import SearchFilters, SearchRequest
from .search.searching import SearchService

log = logging.getLogger("flenski.api.digest")

BERLIN = ZoneInfo("Europe/Berlin")
MAX_TOOL_ROUNDS = 4
# Chat model for digest research/translation (default; the route passes
# the configured settings.chat_model)
DEFAULT_CHAT_MODEL = "mistral-small-latest"

# Publish languages of the digests: keys of every per-language mapping
# in the digest pipeline (must match scripts/generate_rss.py, which
# renders the feeds, and chat/rag.py ANSWER_LANGUAGES, which the chat
# uses for its answer-language feature).
LANGUAGES: dict[str, str] = {
    "de": "Deutsch",
    "da": "Dänisch (dansk)",
    "en": "Englisch (English)",
    "fr": "Französisch (français)",
    "ar": "Arabisch (العربية)",
    "uk": "Ukrainisch (українська)",
}

WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag",
            "Samstag", "Sonntag"]
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
          "August", "September", "Oktober", "November", "Dezember"]

# Available feed periods: calendar-aligned time windows. `question` is
# the user-side phrasing of the research question (always German — the
# search tool queries German documents).
PERIODS: dict[str, dict] = {
    "daily": {"question": ("Welche Sitzungen gab es gestern und welche "
                           "Themen wurden behandelt? Welche Anträge gab "
                           "es? Welche Beschlüsse gab es?")},
    "weekly": {"question": ("Welche Sitzungen gab es in der letzten Woche "
                            "und welche Themen wurden behandelt? Welche "
                            "Anträge gab es? Welche Beschlüsse gab es?")},
    "monthly": {"question": ("Welche Sitzungen gab es im letzten Monat "
                             "und welche Themen wurden behandelt? Welche "
                             "Anträge gab es? Welche Beschlüsse gab es?")},
}


def period_window(period: str, today: date | None = None) -> tuple[date, date]:
    """The calendar-aligned window a digest covers (Europe/Berlin):
    daily = yesterday, weekly = the previous calendar week (Mon–Sun),
    monthly = the previous calendar month (1st to last day)."""
    today = today or datetime.now(BERLIN).date()
    if period == "daily":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if period == "weekly":
        monday_this_week = today - timedelta(days=today.weekday())
        start = monday_this_week - timedelta(days=7)
        return start, start + timedelta(days=6)
    if period == "monthly":
        end = today.replace(day=1) - timedelta(days=1)   # last day prev month
        return end.replace(day=1), end
    raise ValueError(f"unknown period: {period}")


# ---------------------------------------------------------------------------
# Research prompt and tool (mirror chat/rag.py; see module docstring)
# ---------------------------------------------------------------------------

SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search",
        "description": (
            "Durchsucht die Sitzungsdokumente der Stadt Flensburg "
            "(Ratsinformationssystem): Beschlussvorlagen, Beschlusstexte, "
            "Niederschriften, Sitzungspakete, Einladungen, Bekanntmachungen. "
            "Volltextsuche mit Filtern nach Gremium, Dokumenttyp und Datum."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Suchanfrage auf Deutsch"},
                "limit": {"type": "integer",
                          "description": "Maximale Trefferanzahl (Standard 10)"},
                "mode": {"type": "string",
                         "enum": ["hybrid", "lexical", "semantic"],
                         "description": "Suchmodus (Standard hybrid)"},
                "committee": {"description": "Gremiumsname(n), z. B. 'Hauptausschuss'",
                              "anyOf": [{"type": "string"},
                                        {"type": "array", "items": {"type": "string"}}]},
                "doc_type": {"description": "Dokumenttyp(en): minutes, resolution draft, "
                                            "session package, ...",
                             "anyOf": [{"type": "string"},
                                       {"type": "array", "items": {"type": "string"}}]},
                "date_from": {"type": "string",
                              "description": "frühestes Sitzungsdatum YYYY-MM-DD"},
                "date_to": {"type": "string",
                            "description": "spätestes Sitzungsdatum YYYY-MM-DD"},
                "recency_boost": {"type": "number",
                                  "description": "0 (aus) bis 1 (neuere Dokumente bevorzugen)"},
            },
            "required": ["query"],
        },
    },
}

DIGEST_ADDON = (
    "\n\nZusatz für diese Aufgabe: Du erstellst den Rückblick für den "
    "RSS-Feed von Flenski.\n"
    "- Recherchiere mit mehreren gezielten Suchen im angegebenen "
    "Zeitraum: Sitzungen und ihre Themen, Anträge und Beschlüsse. "
    "Liste als Themen NUR inhaltliche Punkte – KEINE prozeduralen "
    "Tagesordnungspunkte wie 'Bestätigung der Tagesordnung', "
    "'Feststellung der Beschlussfähigkeit' oder 'Begrüßung'.\n"
    "- Die Felder 'decision' (Anträge) und 'result' (Beschlüsse) "
    "enthalten NUR das Ergebnis in KURZER Form (z. B. 'angenommen', "
    "'abgelehnt', 'einstimmig beschlossen', 'zur Prüfung an die "
    "Verwaltung überwiesen'). KEINE langen Beschlusstexte, "
    "Begründungen, Prüfungs- oder Aufgabenkataloge – solche Inhalte "
    "gehören in KURZER Form in die summary der Sitzung.\n"
    "- Jede Sitzung in 'meetings' bekommt im Feld 'summary' eine "
    "KURZE Beschreibung in 1–3 Sätzen: WORUM ging es in der Sitzung – "
    "Anlass, behandelte Fragen und die Tendenz der Ergebnisse, "
    "bürgerfreundlich und ohne Fachjargon. KEINE reine Aufzählung von "
    "Anträgen und Beschlüssen; die strukturierten Listen (topics, "
    "motions, decisions) ergänzen die Zusammenfassung nur.\n"
    "- Das Feld 'summary' folgt IMMER genau dieser Struktur – ohne "
    "Ausnahme, immer wenn es Sitzungen oder Inhalte gab:\n"
    "  1. EIN kurzer Einleitungssatz, der den Zeitraum in einem Satz "
    "zusammenfasst (wichtigste Entwicklung; KEINE Floskeln, NICHT "
    "erwähnen, dass Sitzungen 'stattgefunden haben').\n"
    "  2. Danach Aufzählungspunkte: jede Zeile beginnt mit '- ', ein "
    "Eintrag pro Sitzung – Gremium und Datum und in kurzen Worten, "
    "WORUM es in der Sitzung ging (Anlass, zentrale Fragen, "
    "wesentliche Ergebnisse); nur bei Bedarf die wichtigsten "
    "Anträge/Beschlüsse mit Ergebnis. Die Auflistung ist KEINE reine "
    "Antrags- und Beschlussliste.\n"
    "  3. Nur WENN es übergreifende Zusammenhänge gibt: ein kurzer "
    "Absatz danach.\n"
    "  Kein Fließtext mit mehreren Sätzen in Folge – Aufzählungen "
    "IMMER als '- '-Liste. Keine Füllwörter, keine Schlussfloskeln, "
    "keine Hinweise an die Leser.\n"
    "- GAB ES NICHTS im Zeitraum (keine Sitzungen, Anträge oder "
    "Beschlüsse), halte 'summary' SEHR KURZ: nur ein bis zwei Sätze "
    "ohne Fülltext, ohne Hinweise und ohne Empfehlungen – z. B. "
    "'Im Zeitraum X fanden keine öffentlichen Sitzungen statt; es "
    "wurden keine Anträge oder Beschlüsse veröffentlicht.' Nutze dann "
    "meetings: [].\n"
    "- Übernehme Bezeichnungen und Ergebnisse wörtlich aus den "
    "Werkzeugergebnissen, erfinde nichts.\n"
    "- Wenn zu einer Sitzung, einem Thema, einem Antrag oder einem "
    "Beschluss eine URL aus den Werkzeugergebnissen bekannt ist, trage "
    "sie in das jeweilige 'source_url'-Feld ein (sonst null), damit "
    "Leser das Originaldokument öffnen können.\n"
    "- Gib das Ergebnis als strukturiertes JSON zurück, das dem "
    "geforderten Schema folgt. Nutze leere Listen, wenn es zu einem "
    "Punkt nichts gibt, und null für unbekannte optionale Felder."
)


def research_system_prompt() -> str:
    """The digest research prompt: Flenski's persona, today's date
    (Europe/Berlin) for relative time expressions, the rules and the
    digest-specific addon."""
    now = datetime.now(BERLIN)
    weekday = WEEKDAYS[now.weekday()]
    month = MONTHS[now.month - 1]
    return (
        "Du bist Flenski, ein freundlicher Assistent, der Bürgerinnen und "
        "Bürger der Stadt Flensburg über die lokale Stadtpolitik informiert.\n"
        "Du hast Zugriff auf ein Suchwerkzeug ('search'), mit dem du die "
        "veröffentlichten Sitzungsdokumente des Ratsinformationssystems "
        "durchsuchen kannst: Beschlussvorlagen, Beschlusstexte, "
        "Niederschriften, Sitzungspakete, Bekanntmachungen und mehr.\n"
        "\n"
        f"Heute ist {weekday}, der {now.day}. {month} {now.year} "
        "(Zeitzone Europe/Berlin).\n"
        "- Recherchiere immer zuerst mit dem search-Werkzeug, bevor du "
        "inhaltlich antwortest. Stelle gezielte deutsche Suchanfragen.\n"
        "- Antworte auf Deutsch, klar und verständlich, ohne "
        "Verwaltungsjargon.\n"
        "- Antworte nur mit Fakten aus den Werkzeugergebnissen.\n"
        "- Erfinde keine Beschlüsse, Zahlen oder Dokumente.\n"
        "- Nenne die Herkunft wichtiger Aussagen.\n"
        "- Halte die Antwort kurz und bürgerfreundlich."
        + DIGEST_ADDON
    )


# ---------------------------------------------------------------------------
# Structured digest (pydantic validation; enforced by Mistral via
# response_format json_schema, see DIGEST_RESPONSE_FORMAT)
# ---------------------------------------------------------------------------

class DigestTopic(BaseModel):
    """Ein Thema der Sitzung."""
    title: str
    source_url: str | None = None


class DigestMotion(BaseModel):
    """Ein Antrag der Sitzung (Beschlussvorlage / Drucksache)."""
    title: str
    decision: str | None = None   # Ergebnis, falls bereits entschieden
    source_url: str | None = None


class DigestDecision(BaseModel):
    """Ein Beschluss der Sitzung."""
    title: str
    result: str | None = None     # z. B. 'einstimmig beschlossen', 'abgelehnt'
    source_url: str | None = None


class DigestMeeting(BaseModel):
    committee: str
    date: str | None = None       # YYYY-MM-DD
    summary: str = ""            # kurz: worum es in der Sitzung ging
    source_url: str | None = None
    topics: list[DigestTopic] = Field(default_factory=list)
    motions: list[DigestMotion] = Field(default_factory=list)
    decisions: list[DigestDecision] = Field(default_factory=list)


class Digest(BaseModel):
    period_start: str             # YYYY-MM-DD
    period_end: str               # YYYY-MM-DD
    summary: str
    meetings: list[DigestMeeting] = Field(default_factory=list)


def _nullable(item: dict) -> dict:
    return {"anyOf": [item, {"type": "null"}]}


DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "period_start": {"type": "string"},
        "period_end": {"type": "string"},
        "summary": {"type": "string"},
        "meetings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "committee": {"type": "string"},
                    "date": _nullable({"type": "string"}),
                    "summary": {"type": "string"},
                    "source_url": _nullable({"type": "string"}),
                    "topics": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "source_url": _nullable({"type": "string"}),
                            },
                            "required": ["title", "source_url"],
                            "additionalProperties": False,
                        },
                    },
                    "motions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "decision": _nullable({"type": "string"}),
                                "source_url": _nullable({"type": "string"}),
                            },
                            "required": ["title", "decision", "source_url"],
                            "additionalProperties": False,
                        },
                    },
                    "decisions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "result": _nullable({"type": "string"}),
                                "source_url": _nullable({"type": "string"}),
                            },
                            "required": ["title", "result", "source_url"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["committee", "date", "summary", "source_url",
                             "topics", "motions", "decisions"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["period_start", "period_end", "summary", "meetings"],
    "additionalProperties": False,
}

DIGEST_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "schema": DIGEST_SCHEMA,
        "name": "weekly_digest",
        "strict": True,
    },
}


# ---------------------------------------------------------------------------
# Research: agentic search rounds + structured final answer
# ---------------------------------------------------------------------------

def run_tool_search(service: SearchService, arguments: dict) -> str:
    """Execute the `search` tool in-process (same request and response
    as POST /search, which the MCP server exposes to external clients)
    and return the response JSON for the chat model."""
    request = SearchRequest(
        query=arguments.get("query", "Sitzung"),
        limit=arguments.get("limit", 10),
        mode=arguments.get("mode", "hybrid"),
        filters=SearchFilters(
            committee=arguments.get("committee"),
            type=arguments.get("doc_type"),
            date_from=arguments.get("date_from"),
            date_to=arguments.get("date_to"),
        ),
        recency_boost=arguments.get("recency_boost", 0.0),
    )
    result = service.search(request)
    return json.dumps({
        "query": request.query,
        "mode": request.mode,
        "limit": request.limit,
        "recency_boost": request.recency_boost,
        "filters": request.filters.model_dump(exclude_none=True) or None,
        "count": len(result.hits),
        "results": result.hits,
    }, ensure_ascii=False)


async def generate_digest(client: Mistral, service: SearchService,
                          period: str, start: date, end: date,
                          model: str = DEFAULT_CHAT_MODEL,
                          ) -> tuple[Digest, dict[str, int]]:
    """Ask the period's question for the given window, let the model
    research with the search tool (same rounds as the interactive
    chat), then force a structured JSON answer. Returns the validated
    digest and the accumulated token usage."""
    question = (f"{PERIODS[period]['question']} "
                f"(Zeitraum: {start.isoformat()} bis {end.isoformat()})")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": research_system_prompt()},
        {"role": "user", "content": question},
    ]
    usage = {"prompt": 0, "completion": 0}

    for _ in range(MAX_TOOL_ROUNDS):
        resp = await client.chat.complete_async(
            model=model, messages=messages, tools=[SEARCH_TOOL])
        msg = resp.choices[0].message
        if resp.usage is not None:
            usage["prompt"] += resp.usage.prompt_tokens or 0
            usage["completion"] += resp.usage.completion_tokens or 0
        tool_calls = msg.tool_calls or []
        if not tool_calls:
            break
        messages.append({
            "role": "assistant",
            "content": msg.content or None,
            "tool_calls": [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name,
                              "arguments": tc.function.arguments}}
                for tc in tool_calls
            ],
        })
        for tc in tool_calls:
            try:
                arguments = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                arguments = {"query": tc.function.arguments}
            if not isinstance(arguments.get("query"), str) \
                    or not arguments["query"].strip():
                arguments["query"] = "Sitzung"
            try:
                result_text = await run_in_threadpool(run_tool_search,
                                                      service, arguments)
            except Exception as err:  # Qdrant/embedding problems
                log.exception("digest search failed")
                result_text = json.dumps({"error": f"search failed: {err}"})
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "name": tc.function.name, "content": result_text})

    # Final structured answer: no tools, JSON enforced by the schema
    resp = await client.chat.complete_async(
        model=model, messages=messages,
        response_format=DIGEST_RESPONSE_FORMAT)
    if resp.usage is not None:
        usage["prompt"] += resp.usage.prompt_tokens or 0
        usage["completion"] += resp.usage.completion_tokens or 0

    content = resp.choices[0].message.content or "{}"
    digest = Digest.model_validate_json(content)
    # Guard against a model ignoring the requested period
    digest.period_start = digest.period_start or start.isoformat()
    digest.period_end = digest.period_end or end.isoformat()
    return digest, usage


# ---------------------------------------------------------------------------
# Translation of the researched digest into the publish languages
# ---------------------------------------------------------------------------

TRANSLATION_ADDON = (
    "\n\nZusatz für diese Aufgabe: Du übersetzt ein bereits "
    "recherchiertes RSS-Digest (JSON) vom Deutschen in die "
    "Antwortsprache.\n"
    "- Übersetze NUR die Textfelder: 'summary' (gesamt und je Sitzung), "
    "die Titel der Themen, Anträge und Beschlüsse sowie die kurzen "
    "Ergebnisfelder 'decision' und 'result' (z. B. 'angenommen' → "
    "entsprechendes Wort der Zielsprache).\n"
    "- Behalte ALLE anderen Felder unverändert bei: 'committee', 'date', "
    "'period_start', 'period_end', alle 'source_url' und die gesamte "
    "Listenstruktur (gleiche Anzahl Einträge, gleiche Reihenfolge, "
    "leere Listen bleiben leer).\n"
    "- Halte die Struktur der 'summary' genau so wie im Original "
    "(Einleitungssatz, '- '-Aufzählung pro Sitzung).\n"
    "- Übersetze bürgerfreundlich und ohne Fachjargon; Eigennamen von "
    "Gremien, Personen und Dokumenttiteln bleiben unübersetzt.\n"
    "- Gib das Ergebnis als strukturiertes JSON zurück, das dem "
    "geforderten Schema folgt."
)


def translation_system_prompt(language: str) -> str:
    """Prompt for the digest translation: a hard target-language rule
    (bilingual, like the chat's language reminders — a plain German
    instruction is occasionally ignored by the chat model) plus the
    translation rules."""
    name = LANGUAGES.get(language, LANGUAGES["de"])
    english = {"de": "German", "da": "Danish", "en": "English",
               "fr": "French", "ar": "Arabic",
               "uk": "Ukrainian"}.get(language, "German")
    return (
        "Du bist Flenski, ein Übersetzer für RSS-Digests der Flensburger "
        "Stadtpolitik.\n"
        f"WICHTIG: Der gesamte übersetzte Text ist auf {name} zu "
        "schreiben — unabhängig von der Sprache der Vorlage. "
        f"Reminder: All translated text must be in {english}.\n"
        "Die Sitzungsdokumente sind auf Deutsch; übersetze deine "
        "Antwort vollständig, auch zitierte Fachbegriffe. Eigennamen von "
        "Gremien, Personen und Dokumenttiteln bleiben auf Deutsch."
        + TRANSLATION_ADDON
    )


def _restore_source_fields(source: Digest, translated: Digest) -> Digest:
    """Enforce the identity fields of the German source digest onto its
    translation: period, dates, committee names and all source URLs
    come from the research result, never from the translation model.
    Meetings/lists are paired by position (the prompt demands the same
    structure; a mismatch truncates to the shorter list)."""

    def pair(src: list, dst: list) -> list[tuple]:
        return list(zip(src, dst))

    translated.period_start = source.period_start
    translated.period_end = source.period_end
    for src_m, dst_m in pair(source.meetings, translated.meetings):
        dst_m.committee = src_m.committee
        dst_m.date = src_m.date
        dst_m.source_url = src_m.source_url
        for src_t, dst_t in pair(src_m.topics, dst_m.topics):
            dst_t.source_url = src_t.source_url
        for src_m2, dst_m2 in pair(src_m.motions, dst_m.motions):
            dst_m2.source_url = src_m2.source_url
            dst_m2.decision = dst_m2.decision if src_m2.decision else None
        for src_d, dst_d in pair(src_m.decisions, dst_m.decisions):
            dst_d.source_url = src_d.source_url
            dst_d.result = dst_d.result if src_d.result else None
    return translated


async def translate_digest(client: Mistral, digest: Digest,
                           language: str,
                           model: str = DEFAULT_CHAT_MODEL,
                           ) -> tuple[Digest, dict[str, int]]:
    """Translate a researched German digest into another publish
    language (LANGUAGES key, 'de' returns the input unchanged).
    Structured output (same schema as the research) keeps the digest
    machine-readable; identity fields are restored from the source
    afterwards. Returns the translated digest and the token usage."""
    if language == "de":
        return digest, {"prompt": 0, "completion": 0}

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": translation_system_prompt(language)},
        {"role": "user",
         "content": json.dumps(digest.model_dump(), ensure_ascii=False)},
    ]

    resp = await client.chat.complete_async(
        model=model, messages=messages,
        response_format=DIGEST_RESPONSE_FORMAT)
    usage = {"prompt": 0, "completion": 0}
    if resp.usage is not None:
        usage["prompt"] = resp.usage.prompt_tokens or 0
        usage["completion"] = resp.usage.completion_tokens or 0

    translated = Digest.model_validate_json(
        resp.choices[0].message.content or "{}")
    return _restore_source_fields(digest, translated), usage
