#!/usr/bin/env python3
"""
RSS digests of the Ratsinformationssystem.

Library for scripts/generate_rss.py (run via cron, see the crontab in
that script and the `rss` compose service): the chat model researches a
time window (daily / weekly / monthly, see PERIODS) with the search tool
(same agentic RAG as the interactive chat, see rag.py) and then returns
a *structured* JSON digest (Mistral structured output via
response_format) — meetings, topics, motions (Anträge) and decisions
(Beschlüsse). The digest is rendered as RSS 2.0 with exactly ONE entry
per period: a detailed summary plus the structured details of every
meeting. The entry's guid is stable for the period, so a regenerated
feed UPDATES the entry in feed readers instead of duplicating it.

Besides the German original, the digest is published in Dansk,
English and Français (see LANGUAGES): the researched German digest is
translated by the model (translate_digest, same structured schema), so
every language reports the same facts. The German files keep their
names (feed_<period>.xml); the translations are written as
feed_<period>_<language>.xml.

The rendered XML is written to static files (data/rss/feed_<period>.xml)
that the web container serves at /rss/<file> — publicly on its own
subdomain, rssflenski.hendrikgoebel.de, without basic auth. The
generator itself is not exposed over HTTP anywhere.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from xml.sax.saxutils import escape

from mistralai.client import Mistral
from pydantic import BaseModel, Field, ValidationError

from rag import (ANSWER_LANGUAGES, BERLIN, CHAT_MODEL, MAX_TOOL_ROUNDS,
                 MISTRAL_API_KEY, SEARCH_TOOL, language_reminder, mcp_search,
                 system_prompt)

log = logging.getLogger("flenski.rss")

# Public URL of the feed: served as a static file by the web container,
# publicly on its own subdomain (see deploy/nginx-flenski.conf).
FEED_BASE_URL = os.environ.get(
    "FEED_BASE_URL", "https://rssflenski.hendrikgoebel.de")

# Languages the digests are published in (same set as the chat's answer
# languages, rag.ANSWER_LANGUAGES). The German digest is researched by
# the model; the other languages are translations of it (see
# translate_digest), so all languages report the same facts. `rss_tag`
# goes into the feed's <language> element, the other entries localize
# the rendered feed (period labels, section headings, channel text).
LANGUAGES: dict[str, dict] = {
    "de": {"name": "Deutsch", "rss_tag": "de-DE",
           "on_date": "am",
           "channel_description": (
               "Sitzungen, Themen, Anträge und Beschlüsse – automatisch "
               "recherchiert von Flenski, dem KI-Assistenten für die "
               "Flensburger Stadtpolitik.")},
    "da": {"name": "Dansk", "rss_tag": "da-DK",
           "on_date": "d.",
           "channel_description": (
               "Møder, emner, beslutningsforslag og beslutninger – "
               "automatisk undersøgt af Flenski, AI-assistenten for "
               "Flensborgs kommunalpolitik.")},
    "en": {"name": "English", "rss_tag": "en-GB",
           "on_date": "on",
           "channel_description": (
               "Meetings, topics, motions and decisions — automatically "
               "researched by Flenski, the AI assistant for Flensburg "
               "city politics.")},
    "fr": {"name": "Français", "rss_tag": "fr-FR",
           "on_date": "le",
           "channel_description": (
               "Séances, sujets, motions et décisions — recherchés "
               "automatiquement par Flenski, l'assistant IA de la "
               "politique municipale de Flensburg.")},
}
# "… aus dem Ratsinformationssystem Flensburg" (channel title suffix)
_CHANNEL_TITLE_SUFFIX = {
    "de": "aus dem Ratsinformationssystem Flensburg",
    "da": "fra Flensburgs rådsinformationssystem",
    "en": "from the Flensburg council information system",
    "fr": "du système d'information du conseil de Flensburg",
}

# List section headings inside an entry (Themen/Anträge/Beschlüsse)
SECTION_HEADINGS = {
    "de": ("Themen", "Anträge", "Beschlüsse"),
    "da": ("Emner", "Beslutningsforslag", "Beslutninger"),
    "en": ("Topics", "Motions", "Decisions"),
    "fr": ("Sujets", "Motions", "Décisions"),
}

# Available feed periods: calendar-aligned time windows.
#   daily:   yesterday
#   weekly:  the previous calendar week (Mon–Sun)
#   monthly: the previous calendar month (1st–last day)
# `question` is the user-side phrasing of the research question (always
# German: the search tool queries German documents). `labels` holds the
# period's display name per language (feed/entry titles, FlensNews
# headings). Generation is triggered by cron (see the crontab in
# scripts/generate_rss.py): the daily feed every morning, the weekly
# feed on Monday morning, the monthly feed on the 1st of each month.
PERIODS: dict[str, dict] = {
    "daily": {"labels": {"de": "Tagesrückblick",
                         "da": "Dagens tilbageblik",
                         "en": "Daily digest",
                         "fr": "Résumé quotidien"},
              "question": ("Welche Sitzungen gab es gestern und welche "
                           "Themen wurden behandelt? Welche Anträge gab "
                           "es? Welche Beschlüsse gab es?")},
    "weekly": {"labels": {"de": "Wochenrückblick",
                          "da": "Ugens tilbageblik",
                          "en": "Weekly digest",
                          "fr": "Résumé hebdomadaire"},
               "question": ("Welche Sitzungen gab es in der letzten Woche "
                            "und welche Themen wurden behandelt? Welche "
                            "Anträge gab es? Welche Beschlüsse gab es?")},
    "monthly": {"labels": {"de": "Monatsrückblick",
                           "da": "Månedens tilbageblik",
                           "en": "Monthly digest",
                           "fr": "Résumé mensuel"},
                "question": ("Welche Sitzungen gab es im letzten Monat "
                              "und welche Themen wurden behandelt? Welche "
                              "Anträge gab es? Welche Beschlüsse gab es?")},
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


# ---------------------------------------------------------------------------
# Structured digest (pydantic validation; enforced by Mistral via
# response_format json_schema, see DIGEST_RESPONSE_FORMAT)
# ---------------------------------------------------------------------------

class DigestTopic(BaseModel):
    """Ein Thema der Sitzung."""
    title: str
    source_url: str | None = None  # URL des zugehörigen Dokuments, falls bekannt


class DigestMotion(BaseModel):
    """Ein Antrag der Sitzung (Beschlussvorlage / Drucksache)."""
    title: str
    decision: str | None = None   # Ergebnis, falls bereits entschieden
    source_url: str | None = None  # URL des Dokuments, falls bekannt


class DigestDecision(BaseModel):
    """Ein Beschluss der Sitzung."""
    title: str
    result: str | None = None     # z. B. 'einstimmig beschlossen', 'abgelehnt'
    source_url: str | None = None  # URL des Dokuments, falls bekannt


class DigestMeeting(BaseModel):
    committee: str
    date: str | None = None       # YYYY-MM-DD
    summary: str = ""            # kurz: worum es in der Sitzung ging
    source_url: str | None = None  # URL eines Sitzungsdokuments (aus den
                                   # Werkzeugergebnissen, nie erfinden)
    topics: list[DigestTopic] = Field(default_factory=list)
    motions: list[DigestMotion] = Field(default_factory=list)
    decisions: list[DigestDecision] = Field(default_factory=list)


class Digest(BaseModel):
    period_start: str             # YYYY-MM-DD
    period_end: str               # YYYY-MM-DD
    summary: str                  # kurze Zusammenfassung der Woche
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
                             "topics",
                             "motions", "decisions"],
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
# Digest generation: agentic search rounds + structured final answer
# ---------------------------------------------------------------------------

def period_window(period: str, today: date | None = None) -> tuple[date, date]:
    """The calendar-aligned window a digest covers (Europe/Berlin):
    daily = yesterday, weekly = the previous calendar week (Mon–Sun),
    monthly = the previous calendar month (1st to last day). `today`
    can be injected for tests; defaults to the current date."""
    today = today or datetime.now(BERLIN).date()
    if period == "daily":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if period == "weekly":
        # Monday of the current week minus 7 days = Monday of last week
        monday_this_week = today - timedelta(days=today.weekday())
        start = monday_this_week - timedelta(days=7)
        return start, start + timedelta(days=6)
    if period == "monthly":
        end = today.replace(day=1) - timedelta(days=1)   # last day prev month
        return end.replace(day=1), end
    raise ValueError(f"unknown period: {period}")


async def generate_digest(client: Mistral,
                           period: str = "weekly") -> tuple[Digest, dict[str, int]]:
    """Ask the period's question (daily/weekly/monthly window), let the
    model research with the search tool (same rounds as the chat), then
    force a structured JSON answer. Returns the validated digest and the
    accumulated token usage."""
    start, end = period_window(period)
    question = (f"{PERIODS[period]['question']} "
                f"(Zeitraum: {start.isoformat()} bis {end.isoformat()})")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt() + DIGEST_ADDON},
        {"role": "user", "content": question},
    ]
    usage = {"prompt": 0, "completion": 0}

    for _ in range(MAX_TOOL_ROUNDS):
        resp = await client.chat.complete_async(
            model=CHAT_MODEL, messages=messages, tools=[SEARCH_TOOL])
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
                result_text = await mcp_search(arguments)
            except Exception as err:  # MCP/Qdrant/API problems
                log.exception("RSS digest search failed")
                result_text = json.dumps({"error": f"search failed: {err}"})
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "name": tc.function.name, "content": result_text})

    # Final structured answer: no tools, JSON enforced by the schema
    resp = await client.chat.complete_async(
        model=CHAT_MODEL, messages=messages,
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


# The translation of a digest (see translate_digest): the German
# research result rendered into another publish language. The model
# translates ONLY the text fields; identity fields (dates, URLs,
# committee names, list structure) are enforced back onto the source
# values after validation, so a translation can never invent or lose
# a source link.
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
    "Gremien bleiben unübersetzt.\n"
    "- Gib das Ergebnis als strukturiertes JSON zurück, das dem "
    "geforderten Schema folgt."
)


def _restore_source_fields(source: Digest,
                            translated: Digest) -> Digest:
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
                            language: str) -> tuple[Digest, dict[str, int]]:
    """Translate a researched German digest into another publish
    language (LANGUAGES key, 'de' returns the input unchanged).
    Structured output (same schema as the research) keeps the digest
    machine-readable; identity fields are restored from the source
    afterwards. Returns the translated digest and the token usage."""
    if language == "de":
        return digest, {"prompt": 0, "completion": 0}

    messages: list[dict[str, Any]] = [
        {"role": "system",
         "content": system_prompt(language) + TRANSLATION_ADDON},
        {"role": "user",
         "content": json.dumps(digest.model_dump(), ensure_ascii=False)},
    ]
    reminder = language_reminder(language)
    if reminder:
        messages.append({"role": "system", "content": reminder})

    resp = await client.chat.complete_async(
        model=CHAT_MODEL, messages=messages,
        response_format=DIGEST_RESPONSE_FORMAT)
    usage = {"prompt": 0, "completion": 0}
    if resp.usage is not None:
        usage["prompt"] = resp.usage.prompt_tokens or 0
        usage["completion"] = resp.usage.completion_tokens or 0

    translated = Digest.model_validate_json(
        resp.choices[0].message.content or "{}")
    return _restore_source_fields(digest, translated), usage


# ---------------------------------------------------------------------------
# RSS 2.0 rendering
# ---------------------------------------------------------------------------

# Markdown-style links in the model's summary ([text](url)) become real
# HTML links. Applied AFTER escaping, so the injected <a> tags stay
# intact while the surrounding text is safe. Bracket characters are
# not escaped by xml.sax.saxutils.escape, so the pattern survives.
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")

# Markdown bold (**text**) becomes <strong>
_MD_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")


def _summary_html(summary: str) -> str:
    """The digest summary as HTML: bullet lines ('- ' / '* ') become a
    <ul> list, other lines form paragraphs (blank-line separated), and
    markdown-style links become <a> tags. The research prompt asks for
    bullet lists whenever something is enumerated."""
    if not summary:
        return ""
    text = escape(summary)
    text = _MD_BOLD.sub(r"<strong>\1</strong>", text)
    text = _MD_LINK.sub(
        r'<a href="\2" target="_blank" rel="noopener">\1</a>', text)

    html: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []

    def close_paragraph() -> None:
        if paragraph:
            html.append("<p>" + " ".join(paragraph) + "</p>")
            paragraph.clear()

    def close_list() -> None:
        if items:
            html.append("<ul>"
                        + "".join(f"<li>{item}</li>" for item in items)
                        + "</ul>")
            items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            close_paragraph()
            close_list()
        elif stripped.startswith(("- ", "* ")):
            close_paragraph()
            items.append(stripped[2:].strip())
        else:
            close_list()
            paragraph.append(stripped)
    close_paragraph()
    close_list()
    return "".join(html)


def _ul(heading: str, li_items: list[str]) -> str:
    """Heading + bullet list. `li_items` must already be safe,
    fully-rendered '<li>…</li>' strings (use _li_detail/_link +
    escape on raw text first)."""
    if not li_items:
        return ""
    return f"<h4>{escape(heading)}</h4><ul>{''.join(li_items)}</ul>"


def _detail_html(text: str) -> tuple[bool, str]:
    """A motion's decision or a decision's result. Returns
    (is_block, html): short texts (a few words like 'angenommen') stay
    inline after "title — "; long texts the model copied verbatim from
    the source document keep their structure instead of becoming one
    inline blob ('- ' bullet lines become a nested list, other lines
    are separated by <br>) and must be rendered as block content after
    the title."""
    if not text:
        return False, ""
    txt = escape(text)
    txt = _MD_BOLD.sub(r"<strong>\1</strong>", txt)
    txt = _MD_LINK.sub(
        r'<a href="\2" target="_blank" rel="noopener">\1</a>', txt)
    lines = [line.strip() for line in txt.splitlines() if line.strip()]
    if len(lines) <= 1 and len(txt) <= 160:
        return False, txt   # short: stays inline after "title — "
    blocks: list[str] = []
    text_buf: list[str] = []
    bullets: list[str] = []

    def flush_text() -> None:
        if text_buf:
            blocks.append("<br>".join(text_buf))
            text_buf.clear()

    def flush_bullets() -> None:
        if bullets:
            blocks.append("<ul>"
                          + "".join(f"<li>{b}</li>" for b in bullets)
                          + "</ul>")
            bullets.clear()

    for line in lines:
        if line.startswith(("- ", "* ")):
            flush_text()
            bullets.append(line[2:].strip())
        else:
            flush_bullets()
            text_buf.append(line)
    flush_text()
    flush_bullets()
    return True, "".join(blocks)


def _li_detail(title_html: str, detail: str) -> str:
    """<li> for a motion/decision: linked title, then the detail —
    inline when short ("— angenommen"), as structured block content
    (new lines, nested lists) when the model returned a long text."""
    is_block, detail_html = _detail_html(detail)
    if not detail_html:
        return f"<li>{title_html}</li>"
    if is_block:
        return f"<li>{title_html}:<br>{detail_html}</li>"
    return f"<li>{title_html} — {detail_html}</li>"


def _link(text: str, url: str | None) -> str:
    """Escaped text, as a link to the source document if one is known.
    Links open in a new tab (the feed is read in FlensNews; losing the
    reading position to a navigation is annoying)."""
    text = escape(text)
    if not url:
        return text
    return (f'<a href="{escape(url)}" target="_blank" '
            f'rel="noopener">{text}</a>')


# Procedural agenda items that appear in the meeting minutes of every
# sitting but are no content — never listed as a topic, even when the
# model puts them into the digest (prompt forbids them too; this is
# the safety net).
_PROCEDURAL_TOPICS = {
    "bestätigung der tagesordnung",
    "bestätigung des protokolls",
    "begrüßung",
    "feststellung der beschlussfähigkeit",
    "tagesordnung",
    "top: tagesordnung",
}


def _is_procedural_topic(title: str) -> bool:
    normalized = title.strip().lower().rstrip(".:")
    return (
        normalized in _PROCEDURAL_TOPICS
        or normalized.startswith("bestätigung der tagesordnung")
    )


def meeting_section(meeting: DigestMeeting,
                    language: str = "de") -> str:
    """One meeting as an HTML section inside the feed entry: heading
    (with a link to the source document if known) and the meeting's
    topics, motions and decisions as lists. Titles of motions and
    decisions link to their source documents when the digest carries
    a URL for them. Section headings are localized (`language` is a
    LANGUAGES key)."""
    on_date = LANGUAGES.get(language, LANGUAGES["de"])["on_date"]
    date_str = meeting.date or ""
    heading = escape(meeting.committee) + \
        (f" {on_date} {escape(date_str)}" if date_str else "")
    if meeting.source_url:
        heading = (f'<a href="{escape(meeting.source_url)}" '
                   f'target="_blank" rel="noopener">{heading}</a>')
    # What the meeting was about, in 1-3 sentences, before the lists
    meeting_summary = escape(meeting.summary or "").strip()
    parts = []
    if meeting_summary:
        parts.append(f"<p>{meeting_summary}</p>")

    # Entries without a title would render as empty bullets — drop them
    topics = [t for t in meeting.topics
              if t.title and t.title.strip()
              and not _is_procedural_topic(t.title)]
    motions = [m for m in meeting.motions
               if m.title and m.title.strip()]
    decisions = [d for d in meeting.decisions
                 if d.title and d.title.strip()]

    topics_label, motions_label, decisions_label = \
        SECTION_HEADINGS.get(language, SECTION_HEADINGS["de"])

    # every topic links to its source document; without a topic URL
    # the meeting's document is the best available source.
    parts.append(_ul(topics_label, [
        f"<li>{_link(t.title, t.source_url or meeting.source_url)}</li>"
        for t in topics
    ]))
    parts.append(_ul(motions_label, [
        _li_detail(_link(m.title, m.source_url), m.decision)
        for m in motions
    ]))
    parts.append(_ul(decisions_label, [
        _li_detail(_link(d.title, d.source_url), d.result)
        for d in decisions
    ]))
    sections = "".join(parts)
    if not sections:
        return ""
    return f"<h3>{heading}</h3>{sections}"


def render_feed(digest: Digest, base_url: str,
                period: str = "weekly",
                language: str = "de") -> str:
    """RSS 2.0 XML with EXACTLY ONE entry per period: the detailed
    summary plus the structured details of every meeting, all in the
    entry's description. The guid is stable for the period, so a
    regenerated feed UPDATES the existing entry in feed readers (new
    pubDate/lastBuildDate) instead of adding a duplicate. `language`
    (a LANGUAGES key) localizes the channel and section headings; the
    digest content itself must already be in that language (German
    research result from generate_digest, translation from
    translate_digest)."""
    meta = LANGUAGES.get(language, LANGUAGES["de"])
    label = PERIODS[period]["labels"][language]
    title_suffix = _CHANNEL_TITLE_SUFFIX.get(language,
                                              _CHANNEL_TITLE_SUFFIX["de"])
    built_at = datetime.now(BERLIN)
    # The feed's own public URL, e.g.
    # https://rssflenski.hendrikgoebel.de/weekly.xml (see deploy/
    # nginx-rssflenski.conf) — used for the channel and the entry.
    feed_url = escape(base_url.rstrip("/") + f"/{period}.xml")
    period_range = f"{escape(digest.period_start)} – {escape(digest.period_end)}"

    # Entry content: the (long) summary — one <p> per paragraph — then
    # one section per meeting (newest first) with topics, motions and
    # decisions. The HTML goes into the XML inside a CDATA section
    # (standard RSS practice for HTML descriptions, and it keeps the
    # already-escaped text intact); `]]>` cannot occur because every
    # `>` in text position is escaped.
    description = _summary_html(digest.summary)
    meetings = sorted(digest.meetings, key=lambda m: m.date or "",
                      reverse=True)
    for meeting in meetings:
        description += meeting_section(meeting, language)

    guid = f"flenski-{period}-{escape(digest.period_start)}"
    if language != "de":
        guid += f"-{language}"

    items = (
        "    <item>\n"
        f"      <title>{label}: {period_range}</title>\n"
        f"      <link>{feed_url}</link>\n"
        f"      <description><![CDATA[{description}]]></description>\n"
        f"      <guid isPermaLink=\"false\">{guid}</guid>\n"
        f"      <pubDate>{format_datetime(built_at)}</pubDate>\n"
        "    </item>\n"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>Flenski – {label} {title_suffix}</title>\n"
        f"    <link>{feed_url}</link>\n"
        f"    <description>{escape(meta['channel_description'])}"
        "</description>\n"
        f"    <language>{meta['rss_tag']}</language>\n"
        "    <generator>Flenski</generator>\n"
        f"    <lastBuildDate>{format_datetime(built_at)}</lastBuildDate>\n"
        f"{items}"
        "  </channel>\n"
        "</rss>\n"
    )
