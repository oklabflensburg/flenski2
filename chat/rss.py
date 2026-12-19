#!/usr/bin/env python3
"""
RSS digests of the Ratsinformationssystem.

Library for scripts/generate_rss.py (run via cron, see scripts/cron_refresh.sh
and the `rss` compose service): the chat model researches a time window
(daily / weekly / monthly, see PERIODS) with the search tool (same agentic
RAG as the interactive chat, see rag.py) and then returns a *structured*
JSON digest (Mistral structured output via response_format) — meetings,
topics, motions (Anträge) and decisions (Beschlüsse). The digest is
rendered as RSS 2.0: one summary item plus one item per meeting.

The rendered XML is written to static files (data/rss/feed_<period>.xml)
that the web container serves at /rss/<file> — publicly on its own
subdomain, rssflenski.hendrikgoebel.de, without basic auth. The
generator itself is not exposed over HTTP anywhere.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from xml.sax.saxutils import escape

from mistralai.client import Mistral
from pydantic import BaseModel, Field, ValidationError

from rag import (BERLIN, CHAT_MODEL, MAX_TOOL_ROUNDS, MISTRAL_API_KEY,
                 SEARCH_TOOL, mcp_search, system_prompt)

log = logging.getLogger("flenski.rss")

# Public URL of the feed: served as a static file by the web container,
# publicly on its own subdomain (see deploy/nginx-flenski.conf).
FEED_BASE_URL = os.environ.get(
    "FEED_BASE_URL", "https://rssflenski.hendrikgoebel.de")

# Available feed periods: calendar-aligned time windows.
#   daily:   yesterday
#   weekly:  the previous calendar week (Mon–Sun)
#   monthly: the previous calendar month (1st–last day)
# question is the user-side phrasing of the research question; label is
# the German name used in the feed titles. Generation is triggered by
# cron (see the crontab in scripts/generate_rss.py): the daily feed
# every morning, the weekly feed on Monday morning, the monthly feed on
# the 1st of each month.
PERIODS: dict[str, dict] = {
    "daily": {"label": "Tagesrückblick",
              "question": ("Welche Sitzungen gab es gestern und welche "
                           "Themen wurden behandelt? Welche Anträge gab "
                           "es? Welche Beschlüsse gab es?")},
    "weekly": {"label": "Wochenrückblick",
               "question": ("Welche Sitzungen gab es in der letzten Woche "
                            "und welche Themen wurden behandelt? Welche "
                            "Anträge gab es? Welche Beschlüsse gab es?")},
    "monthly": {"label": "Monatsrückblick",
                "question": ("Welche Sitzungen gab es im letzten Monat "
                             "und welche Themen wurden behandelt? Welche "
                             "Anträge gab es? Welche Beschlüsse gab es?")},
}

DIGEST_ADDON = (
    "\n\nZusatz für diese Aufgabe: Du erstellst den Rückblick für den "
    "RSS-Feed von Flenski.\n"
    "- Recherchiere mit mehreren gezielten Suchen im angegebenen "
    "Zeitraum: Sitzungen und ihre Themen, Anträge und Beschlüsse.\n"
    "- Am Ende gibst du das Ergebnis als strukturiertes JSON zurück, das "
    "dem geforderten Schema folgt. Nutze leere Listen, wenn es zu einem "
    "Punkt nichts gibt, und null für unbekannte optionale Felder.\n"
    "- Übernehme Bezeichnungen, Ergebnisse und Dokument-URLs wörtlich "
    "aus den Werkzeugergebnissen, erfinde nichts."
)


# ---------------------------------------------------------------------------
# Structured digest (pydantic validation; enforced by Mistral via
# response_format json_schema, see DIGEST_RESPONSE_FORMAT)
# ---------------------------------------------------------------------------

class DigestMotion(BaseModel):
    """Ein Antrag der Sitzung (Beschlussvorlage / Drucksache)."""
    title: str
    decision: str | None = None   # Ergebnis, falls bereits entschieden


class DigestDecision(BaseModel):
    """Ein Beschluss der Sitzung."""
    title: str
    result: str | None = None     # z. B. 'einstimmig beschlossen', 'abgelehnt'


class DigestMeeting(BaseModel):
    committee: str
    date: str | None = None       # YYYY-MM-DD
    source_url: str | None = None  # URL eines Sitzungsdokuments (aus den
                                   # Werkzeugergebnissen, nie erfinden)
    topics: list[str] = Field(default_factory=list)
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
                    "source_url": _nullable({"type": "string"}),
                    "topics": {"type": "array", "items": {"type": "string"}},
                    "motions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "decision": _nullable({"type": "string"}),
                            },
                            "required": ["title", "decision"],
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
                            },
                            "required": ["title", "result"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["committee", "date", "source_url", "topics",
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


# ---------------------------------------------------------------------------
# RSS 2.0 rendering
# ---------------------------------------------------------------------------

def _rfc2822(day: str | None, fallback: datetime) -> str:
    if day:
        try:
            dt = datetime.fromisoformat(day)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=BERLIN)
            return format_datetime(dt)
        except ValueError:
            pass
    return format_datetime(fallback)


def _ul(heading: str, items: list[str]) -> str:
    if not items:
        return ""
    lis = "".join(f"<li>{escape(item)}</li>" for item in items)
    return f"<h4>{escape(heading)}</h4><ul>{lis}</ul>"


def meeting_item(meeting: DigestMeeting, built_at: datetime) -> str:
    date_str = meeting.date or ""
    title = f"{meeting.committee}" + (f" am {date_str}" if date_str else "")
    parts = [
        _ul("Themen", meeting.topics),
        _ul("Anträge", [
            m.title + (f" — {m.decision}" if m.decision else "")
            for m in meeting.motions
        ]),
        _ul("Beschlüsse", [
            d.title + (f" — {d.result}" if d.result else "")
            for d in meeting.decisions
        ]),
    ]
    description = "".join(parts) or "<p>Keine Themen gefunden.</p>"
    guid = f"flenski-{escape(meeting.committee)}-{escape(date_str)}"
    return (
        "    <item>\n"
        f"      <title>{escape(title)}</title>\n"
        f"      <link>{escape(meeting.source_url or '')}</link>\n"
        f"      <description>{description}</description>\n"
        f"      <guid isPermaLink=\"false\">{guid}</guid>\n"
        f"      <pubDate>{_rfc2822(meeting.date, built_at)}</pubDate>\n"
        "    </item>\n"
    )


def render_feed(digest: Digest, base_url: str,
                period: str = "weekly") -> str:
    """RSS 2.0 XML: a summary item for the period, then one item per
    meeting (newest first). base_url is the public URL of the feed."""
    label = PERIODS[period]["label"]
    built_at = datetime.now(BERLIN)
    channel_link = escape(base_url.rstrip("/") + "/")
    period_range = f"{escape(digest.period_start)} bis {escape(digest.period_end)}"
    items = (
        "    <item>\n"
        f"      <title>{label}: {period_range}</title>\n"
        f"      <link>{channel_link}</link>\n"
        f"      <description>{escape(digest.summary)}</description>\n"
        f"      <guid isPermaLink=\"false\">flenski-{period}-"
        f"{escape(digest.period_start)}</guid>\n"
        f"      <pubDate>{format_datetime(built_at)}</pubDate>\n"
        "    </item>\n"
    )
    for meeting in sorted(digest.meetings, key=lambda m: m.date or "",
                          reverse=True):
        items += meeting_item(meeting, built_at)
    if not digest.meetings:
        items += (
            "    <item>\n"
            f"      <title>Keine Sitzungen: {label} {period_range}</title>\n"
            f"      <link>{channel_link}</link>\n"
            "      <description>In dem betreffenden Zeitraum wurden keine "
            "Sitzungen gefunden.</description>\n"
            f"      <guid isPermaLink=\"false\">flenski-{period}-keine-"
            f"sitzungen-{escape(digest.period_start)}</guid>\n"
            f"      <pubDate>{format_datetime(built_at)}</pubDate>\n"
            "    </item>\n"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>Flenski – {label} aus dem Ratsinformationssystem"
        " Flensburg</title>\n"
        f"    <link>{channel_link}</link>\n"
        "    <description>Sitzungen, Themen, Anträge und Beschlüsse – "
        "automatisch recherchiert von Flenski, dem KI-Assistenten für "
        "die Flensburger Stadtpolitik.</description>\n"
        "    <language>de-DE</language>\n"
        "    <generator>Flenski</generator>\n"
        f"    <lastBuildDate>{format_datetime(built_at)}</lastBuildDate>\n"
        f"{items}"
        "  </channel>\n"
        "</rss>\n"
    )
