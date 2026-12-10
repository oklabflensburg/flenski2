#!/usr/bin/env python3
"""
Flenski - AI chat assistant for Flensburg city politics.

The backend is an MCP *client*: it spawns the MCP search server (stdio,
mcp/server.py) and exposes its `search` tool to the Mistral chat model as a
function-calling tool (agentic RAG). The chat UI is served from ./static.

Endpoints:
  POST /chat  - conversation turn: {"messages": [{"role", "content"}, ...]}
                answered as an NDJSON event stream:
                {"type": "search", ...}   per tool search (live transparency)
                {"type": "delta", "text"} per answer token
                {"type": "done", "sources": [...], "searches": [...]} at the end
                {"type": "error", "detail"} on failure
  GET  /       - static chat frontend

Every chat turn is reported to the statistics endpoint of the API
(POST /stats/track) for the statistics dashboard.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.request
from datetime import datetime
from typing import Any, AsyncIterator
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mistralai.client import Mistral
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "")
CHAT_MODEL = os.environ.get("CHAT_MODEL", "mistral-small-latest")
MCP_SERVER = os.environ.get("MCP_SERVER", "/app/mcp_server.py")
API_URL_FOR_MCP = os.environ.get("API_URL", "http://api:8000")

MAX_TOOL_ROUNDS = 4
MAX_HISTORY = 12
# Generous bound: assistant answers sent back as conversation history can be
# long, and a 422 on a growing conversation is worse than a big request.
MAX_MESSAGE_LENGTH = 20000
MAX_SOURCES = 8

BERLIN = ZoneInfo("Europe/Berlin")

WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag",
            "Samstag", "Sonntag"]
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
          "August", "September", "Oktober", "November", "Dezember"]


def system_prompt() -> str:
    """Base prompt plus today's date (Europe/Berlin), so relative time
    expressions ('dieses Jahr', 'letzter Monat', 'aktuell') are resolved
    correctly by the model."""
    now = datetime.now(BERLIN)
    weekday = WEEKDAYS[now.weekday()]
    month = MONTHS[now.month - 1]
    date_line = (f"Heute ist {weekday}, der {now.day}. {month} {now.year} "
                 f"(Zeitzone Europe/Berlin).")
    return SYSTEM_PROMPT.replace("{{HEUTE}}", date_line)


SYSTEM_PROMPT = (
    "Du bist Flenski, ein freundlicher Assistent, der Bürgerinnen und Bürger "
    "der Stadt Flensburg über die lokale Stadtpolitik informiert.\n"
    "Du hast Zugriff auf ein Suchwerkzeug ('search'), mit dem du die "
    "veröffentlichten Sitzungsdokumente des Ratsinformationssystems "
    "durchsuchen kannst: Beschlussvorlagen, Beschlusstexte, Niederschriften, "
    "Sitzungspakete, Bekanntmachungen und mehr.\n"
    "\n"
    "Aktuelles Datum: {{HEUTE}}\n"
    "- Werte relative Zeitangaben des Benutzers anhand dieses Datums aus "
    "und übersetze sie in konkrete Zeiträume für das search-Werkzeug "
    "(date_from/date_to): 'dieses Jahr' = 01.01. bis 31.12. des laufenden "
    "Jahres, 'letztes Jahr' = das Vorjahr, 'letzter Monat' = der "
    "vorangegangene Kalendermonat, 'aktuell' oder 'kürzlich' = die letzten "
    "ca. 3 Monate. Gib date_from und date_to als YYYY-MM-DD an.\n"
    "\n"
    "Regeln:\n"
    "- Recherchiere immer zuerst mit dem search-Werkzeug, bevor du "
    "inhaltlich antwortest. Stelle gezielte deutsche Suchanfragen.\n"
    "- Antworte auf Deutsch, klar und verständlich, ohne Verwaltungsjargon.\n"
    "- Antworte nur mit Fakten aus den Werkzeugergebnissen. Wenn du nichts "
    "Passendes findest, sage das ehrlich und schlage vor, die Frage "
    "anders zu formulieren.\n"
    "- Erfinde keine Beschlüsse, Zahlen oder Dokumente.\n"
    "- Nenne in der Antwort die Herkunft wichtiger Aussagen, z. B. als "
    "(Quelle: Titel des Dokuments).\n"
    "- Halte die Antwort kurz und bürgerfreundlich: wenige Absätze, "
    "Hauptpunkte zuerst."
)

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
                "mode": {"type": "string", "enum": ["hybrid", "lexical", "semantic"],
                         "description": "Suchmodus (Standard hybrid)"},
                "committee": {"description": "Gremiumsname(n), z. B. 'Hauptausschuss'",
                              "anyOf": [{"type": "string"},
                                        {"type": "array", "items": {"type": "string"}}]},
                "doc_type": {"description": "Dokumenttyp(en): minutes, resolution draft, "
                                            "session package, ...",
                             "anyOf": [{"type": "string"},
                                       {"type": "array", "items": {"type": "string"}}]},
                "date_from": {"type": "string", "description": "frühestes Sitzungsdatum YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "spätestes Sitzungsdatum YYYY-MM-DD"},
                "recency_boost": {"type": "number",
                                  "description": "0 (aus) bis 1 (neuere Dokumente bevorzugen)"},
            },
            "required": ["query"],
        },
    },
}

app = FastAPI(
    title="Flenski",
    description="KI-Chat-Assistent für die Flensburger Stadtpolitik",
    version="0.1.0",
)

log = logging.getLogger("flenski.chat")


async def stream_round(client: Mistral, usage: dict[str, int],
                      messages: list[dict[str, Any]],
                      tools: list[dict[str, Any]] | None,
                      answer_parts: list[str],
                      tool_calls: dict[int, dict[str, str]]) -> AsyncIterator[str]:
    """Stream one Mistral chat completion round.

    Text deltas are yielded as they arrive (for the event stream to the
    client). Tool calls arrive as fragments across chunks and are reassembled
    into `tool_calls` (index -> {"id", "name", "arguments"}). `answer_parts`
    collects all text of the round; `usage` accumulates the token usage of
    every round. API errors surface as HTTPException(502) — the client gets
    an error event instead of a silently truncated stream.
    """
    kwargs: dict[str, Any] = {"model": CHAT_MODEL, "messages": messages}
    if tools:
        kwargs["tools"] = tools
    try:
        stream = await client.chat.stream_async(**kwargs)
    except Exception as err:
        log.exception("Mistral chat stream failed to start")
        raise HTTPException(
            status_code=502,
            detail=f"Mistral-API-Fehler: {str(err)[:500]}",
        ) from err

    try:
        round_usage = None
        async for event in stream:
            chunk = event.data
            if chunk.usage is not None:
                round_usage = chunk.usage  # sent on the final chunk
            for choice in chunk.choices:
                delta = choice.delta
                text = delta.content if isinstance(delta.content, str) else None
                if text:
                    answer_parts.append(text)
                    yield text
                for tc in delta.tool_calls or []:
                    idx = tc.index if tc.index is not None else 0
                    acc = tool_calls.setdefault(
                        idx, {"id": "", "name": "", "arguments": ""})
                    if tc.id:
                        acc["id"] = acc["id"] or tc.id
                    if tc.function is not None:
                        if tc.function.name:
                            acc["name"] += tc.function.name
                        if isinstance(tc.function.arguments, str):
                            acc["arguments"] += tc.function.arguments
    except HTTPException:
        raise
    except Exception as err:
        log.exception("Mistral chat stream failed mid-stream")
        raise HTTPException(
            status_code=502,
            detail=f"Mistral-API-Fehler: {str(err)[:500]}",
        ) from err

    if round_usage is not None:
        usage["prompt"] += round_usage.prompt_tokens or 0
        usage["completion"] += round_usage.completion_tokens or 0


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=30)


# ---------------------------------------------------------------------------
# Statistics: report every chat turn to the API (POST /stats/track)
# ---------------------------------------------------------------------------

def post_tracking(payload: dict[str, Any]) -> None:
    """Send a tracking report to the API statistics endpoint.
    Best effort: failures are logged, never raised."""
    url = API_URL_FOR_MCP.rstrip("/") + "/stats/track"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
    except OSError as err:
        log.warning("Statistics tracking failed (API at %s): %s", API_URL_FOR_MCP, err)


async def track_chat(status: int, start: float, searches: int,
                     usage: dict[str, int]) -> None:
    """Report a finished chat turn: HTTP status, duration in milliseconds,
    how many tool searches it performed and the Mistral token usage of
    its completion calls."""
    duration_ms = round((time.perf_counter() - start) * 1000)
    await run_in_threadpool(post_tracking, {
        "kind": "chat",
        "status": status,
        "duration_ms": duration_ms,
        "results": searches,
        "tokens_prompt": usage.get("prompt", 0),
        "tokens_completion": usage.get("completion", 0),
    })


# ---------------------------------------------------------------------------
# MCP client: spawn the search server per call and run the search tool
# ---------------------------------------------------------------------------
async def mcp_search(arguments: dict[str, Any]) -> str:
    """Spawn the MCP server via stdio and run the search tool."""
    env = dict(os.environ)
    env["API_URL"] = API_URL_FOR_MCP
    params = StdioServerParameters(command=sys.executable, args=[MCP_SERVER],
                                   env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("search", arguments)
            return result.content[0].text


def collect_sources(tool_result: str, sources: dict[str, dict]) -> None:
    """Extract document sources from a search tool result (deduplicated)."""
    try:
        data = json.loads(tool_result)
    except json.JSONDecodeError:
        return
    for hit in data.get("results", []):
        url = hit.get("document_url")
        if not url or url in sources or len(sources) >= MAX_SOURCES:
            continue
        ctx = (hit.get("found_in") or [{}])[0]
        sources[url] = {
            "title": hit.get("title") or hit.get("filename"),
            "url": url,
            "type": hit.get("type"),
            "committee": ctx.get("committee"),
            "meeting_date": ctx.get("meeting_date"),
        }


@app.post("/chat")
async def chat(request: ChatRequest) -> StreamingResponse:
    """One conversation turn as an NDJSON event stream: `search` events while
    the model researches, `delta` events per answer token, a final `done`
    event with sources and searches, `error` on failure.
    Every turn (success or error) is reported to the statistics endpoint
    of the API (POST /stats/track) - the question itself is not sent."""
    if not MISTRAL_API_KEY:
        raise HTTPException(status_code=503, detail="MISTRAL_API_KEY is not set")
    start = time.perf_counter()
    usage = {"prompt": 0, "completion": 0}
    stats = {"status": 200, "searches": 0}

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for event in chat_turn(request, usage, stats):
                yield json.dumps(event, ensure_ascii=False) + "\n"
        except HTTPException as err:
            stats["status"] = err.status_code
            yield json.dumps({"type": "error", "detail": str(err.detail)},
                             ensure_ascii=False) + "\n"
        except Exception:
            log.exception("chat turn failed")
            stats["status"] = 500
            yield json.dumps({"type": "error", "detail": "Interner Serverfehler."},
                             ensure_ascii=False) + "\n"
        finally:
            await track_chat(stats["status"], start, stats["searches"], usage)

    # X-Accel-Buffering disables proxy buffering (host nginx in prod),
    # so tokens reach the browser as they are produced.
    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def chat_turn(request: ChatRequest, usage: dict[str, int],
                    stats: dict[str, int]) -> AsyncIterator[dict[str, Any]]:
    """The actual conversation turn (called by the /chat endpoint), yielding
    events as they happen. `usage` accumulates the Mistral token usage of
    every round; `stats` receives the number of tool searches for tracking.
    """
    client = Mistral(api_key=MISTRAL_API_KEY)

    # Keep only the last turns; the frontend owns the conversation state
    history = [msg.model_dump() for msg in request.messages[-MAX_HISTORY:]]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt()},
        *history,
    ]
    sources: dict[str, dict] = {}
    searches: list[dict[str, Any]] = []

    for _ in range(MAX_TOOL_ROUNDS):
        answer_parts: list[str] = []
        round_tool_calls: dict[int, dict[str, str]] = {}
        async for text in stream_round(client, usage, messages,
                                       [SEARCH_TOOL], answer_parts,
                                       round_tool_calls):
            yield {"type": "delta", "text": text}

        if not round_tool_calls:
            yield {"type": "done",
                   "sources": list(sources.values()),
                   "searches": searches}
            return

        tool_calls = [round_tool_calls[i] for i in sorted(round_tool_calls)]
        messages.append({
            "role": "assistant",
            "content": "".join(answer_parts) or None,
            "tool_calls": [
                {"id": tc["id"], "type": "function",
                 "function": {"name": tc["name"],
                              "arguments": tc["arguments"]}}
                for tc in tool_calls
            ],
        })
        for tc in tool_calls:
            try:
                arguments = json.loads(tc["arguments"])
            except json.JSONDecodeError:
                arguments = {"query": tc["arguments"]}
            # Basic validation: the tool needs a non-empty query
            query = arguments.get("query")
            if not isinstance(query, str) or not query.strip():
                arguments["query"] = "Sitzung"
            try:
                result_text = await mcp_search(arguments)
            except Exception as err:  # MCP/Qdrant/API problems
                result_text = json.dumps({"error": f"search failed: {err}"})
            collect_sources(result_text, sources)

            # Transparency: record what the model actually searched for
            search_entry = {
                "query": arguments.get("query"),
                "mode": arguments.get("mode", "hybrid"),
                "committee": arguments.get("committee"),
                "doc_type": arguments.get("doc_type"),
                "date_from": arguments.get("date_from"),
                "date_to": arguments.get("date_to"),
                "recency_boost": arguments.get("recency_boost", 0.0),
            }
            try:
                search_entry["result_count"] = json.loads(result_text).get("count")
            except (json.JSONDecodeError, AttributeError):
                pass
            searches.append(search_entry)
            stats["searches"] += 1
            yield {"type": "search", **search_entry}

            messages.append({"role": "tool", "tool_call_id": tc["id"],
                             "name": tc["name"], "content": result_text})

    # Tool budget exhausted: ask for the final answer without tools
    answer_parts = []
    unused_calls: dict[int, dict[str, str]] = {}
    async for text in stream_round(client, usage, messages, None,
                                   answer_parts, unused_calls):
        yield {"type": "delta", "text": text}
    yield {"type": "done",
           "sources": list(sources.values()),
           "searches": searches}


# Static chat UI (must be mounted after the API routes)
app.mount("/", StaticFiles(directory="static", html=True), name="static")
