#!/usr/bin/env python3
"""
Flenski - AI chat assistant for Flensburg city politics.

The backend is an MCP *client*: it spawns the MCP search server (stdio,
mcp/server.py) and exposes its `search` tool to the Mistral chat model as a
function-calling tool (agentic RAG). The chat UI is served from ./static.

Endpoints:
  POST /chat  - conversation turn: {"messages": [{"role", "content"}, ...]}
                returns {"answer": "...", "sources": [...]}
  GET  /      - static chat frontend
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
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
MAX_MESSAGE_LENGTH = 2000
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


async def mistral_complete(client: Mistral, **kwargs: Any):
    """Run a Mistral chat completion; surface API errors as a JSON 502
    instead of an unhandled 500 (plain text, unparseable for the frontend)."""
    try:
        return await run_in_threadpool(client.chat.complete, **kwargs)
    except Exception as err:
        log.exception("Mistral chat completion failed")
        raise HTTPException(
            status_code=502,
            detail=f"Mistral-API-Fehler: {str(err)[:500]}",
        ) from err


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=30)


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
async def chat(request: ChatRequest) -> dict:
    """One conversation turn: research with the search tool, then answer."""
    if not MISTRAL_API_KEY:
        raise HTTPException(status_code=503, detail="MISTRAL_API_KEY is not set")

    client = Mistral(api_key=MISTRAL_API_KEY)

    # Keep only the last turns; the frontend owns the conversation state
    history = [msg.model_dump() for msg in request.messages[-MAX_HISTORY:]]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt()},
        *history,
    ]
    sources: dict[str, dict] = {}
    searches: list[dict[str, Any]] = []

    for round_index in range(MAX_TOOL_ROUNDS):
        response = await mistral_complete(
            client, model=CHAT_MODEL, messages=messages,
            tools=[SEARCH_TOOL])
        message = response.choices[0].message
        tool_calls = getattr(message, "tool_calls", None)

        if not tool_calls:
            return {"answer": message.content or "",
                    "sources": list(sources.values()),
                    "searches": searches}

        messages.append({
            "role": "assistant",
            "content": message.content or None,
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

            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "name": tc.function.name, "content": result_text})

    # Tool budget exhausted: ask for the final answer without tools
    response = await mistral_complete(client, model=CHAT_MODEL,
                                      messages=messages)
    return {"answer": response.choices[0].message.content or "",
            "sources": list(sources.values()),
            "searches": searches}


# Static chat UI (must be mounted after the API routes)
app.mount("/", StaticFiles(directory="static", html=True), name="static")
