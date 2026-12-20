#!/usr/bin/env python3
"""
Flenski - AI chat assistant for Flensburg city politics.

The backend is an MCP *client*: it spawns the MCP search server (stdio,
mcp/server.py) and exposes its `search` tool to the Mistral chat model as a
function-calling tool (agentic RAG). The chat UI is served from ./static.

Endpoints:
  POST /chat  - conversation turn: {"messages": [{"role", "content"}, ...],
                "language": "de|da|en|fr"} (optional, default "de")
                answered as an NDJSON event stream:
                {"type": "search", ...}   per tool search (live transparency)
                {"type": "delta", "text"} per answer token
                {"type": "done", "sources": [...], "searches": [...]} at the end
                {"type": "error", "detail"} on failure
  POST /translate - {"text": "<German text or HTML>", "language": "da|en|fr"}
                -> {"text": "<translated>"}; used by FlensNews to
                translate German-only archive digests into the chosen
                language at retrieval time (the pre-generated language
                feeds are always preferred)
  GET  /       - static chat frontend

Every chat turn is reported to the statistics endpoint of the API
(POST /stats/track) for the statistics dashboard.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from html import escape as html_escape
from html.parser import HTMLParser
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from mistralai.client import Mistral
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from rag import (ANSWER_LANGUAGES, API_URL_FOR_MCP, CHAT_MODEL,
                 MAX_TOOL_ROUNDS, MISTRAL_API_KEY, SEARCH_TOOL,
                 language_reminder, mcp_search, system_prompt)

MAX_HISTORY = 12
# Generous bound: assistant answers sent back as conversation history can be
# long, and a 422 on a growing conversation is worse than a big request.
MAX_MESSAGE_LENGTH = 20000
MAX_SOURCES = 8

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
    # Answer language chosen in the UI (keys of rag.ANSWER_LANGUAGES);
    # the model translates its answer into it. Searches stay German.
    language: str = Field(default="de",
                          pattern="^(%s)$" % "|".join(ANSWER_LANGUAGES))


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
    The answer is translated into request.language (de/da/en/fr, default
    de) via the system prompt; searches stay German because the
    documents are German.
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


# ---------------------------------------------------------------------------
# Translation of retrieved German content (used by FlensNews for archive
# digests that predate their pre-generated language variants)
# ---------------------------------------------------------------------------

# Bound on the text to translate: generous enough for a full digest
# description (HTML), small enough to keep a misused endpoint cheap.
MAX_TRANSLATE_LENGTH = 50000
MAX_TRANSLATE_SEGMENTS = 400

# The HTML is NOT sent to the model (chat models do not reliably
# reproduce large markup verbatim). Instead, the translatable text
# segments are extracted, translated as a numbered list and
# re-assembled into the untouched markup — structure, tags and links
# cannot get lost in translation.
TRANSLATION_ADDON = (
    "\n\nZusatz für diese Aufgabe: Du übersetzt die nummerierten "
    "deutschen Textabschnitte in die Antwortsprache.\n"
    "- Übersetze JEDES Segment einzeln; die Abschnittsnummern bleiben "
    "unverändert und jedes Segment bleibt ein eigener Eintrag.\n"
    "- Übersetze nur den Text: Zahlen, Daten und URLs bleiben exakt "
    "wie im Original. Eigennamen von Gremien, Personen und "
    "Dokumenttiteln bleiben auf Deutsch.\n"
    "- Gib keine Einleitung oder Kommentare – nur das geforderte JSON."
)


class _HtmlTokenizer(HTMLParser):
    """Splits HTML into a flat token list:
    ("tag", raw) for every tag and ("text", data) for character data
    (entities resolved by HTMLParser). Used to translate only the
    text of an HTML fragment while keeping the markup intact."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs) -> None:
        self.tokens.append(("tag", self.get_starttag_text() or f"<{tag}>"))

    def handle_startendtag(self, tag, attrs) -> None:
        self.tokens.append(("tag", self.get_starttag_text() or f"<{tag} />"))

    def handle_endtag(self, tag) -> None:
        self.tokens.append(("tag", f"</{tag}>"))

    def handle_data(self, data) -> None:
        self.tokens.append(("text", data))


def _extract_segments(html: str) -> tuple[list[tuple[str, str]],
                                          list[int]]:
    """Tokenize `html` and number every non-whitespace text segment.
    Returns (tokens, segment_token_indices): the indices into `tokens`
    of the text tokens to translate, in document order."""
    tokenizer = _HtmlTokenizer()
    tokenizer.feed(html)
    tokenizer.close()
    indices = [i for i, (kind, value) in enumerate(tokenizer.tokens)
               if kind == "text" and value.strip()]
    return tokenizer.tokens, indices


def _reassemble(tokens: list[tuple[str, str]],
                translations: dict[int, str]) -> str:
    """Rebuild the HTML: tags and whitespace stay as they were,
    translated text segments replace the originals (leading/trailing
    whitespace of a segment is preserved)."""
    out: list[str] = []
    for i, (kind, value) in enumerate(tokens):
        if kind == "tag":
            out.append(value)
        elif i in translations:
            translated = translations[i]
            leading = value[:len(value) - len(value.lstrip())]
            trailing = value[len(value.rstrip()):]
            out.append(f"{leading}{html_escape(translated, quote=False)}"
                       f"{trailing}")
        else:
            out.append(html_escape(value, quote=False))
    return "".join(out)


_TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "text": {"type": "string"},
                },
                "required": ["n", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["translations"],
    "additionalProperties": False,
}

_TRANSLATE_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"schema": _TRANSLATE_SCHEMA,
                    "name": "translations", "strict": True},
}


class TranslateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TRANSLATE_LENGTH)
    # German needs no translation — the endpoint is for the other
    # publish languages (same set as rag.ANSWER_LANGUAGES minus de).
    language: str = Field(pattern="^(da|en|fr)$")


@app.post("/translate")
async def translate(request: TranslateRequest) -> dict[str, str]:
    """Translate a German HTML fragment (a retrieved digest
    description) into da/en/fr: the text segments are extracted,
    translated as a numbered list in ONE completion (structured
    output) and re-assembled into the untouched markup. Used by
    FlensNews to translate archive digests that only exist in German
    into the reader's chosen language, right after retrieval."""
    if not MISTRAL_API_KEY:
        raise HTTPException(status_code=503, detail="MISTRAL_API_KEY is not set")

    tokens, segment_indices = _extract_segments(request.text)
    if not segment_indices:
        return {"text": request.text}
    if len(segment_indices) > MAX_TRANSLATE_SEGMENTS:
        raise HTTPException(status_code=422, detail="zu viele Textabschnitte")

    numbered = "\n".join(
        f"{n}: {tokens[i][1].strip()}"
        for n, i in enumerate(segment_indices, start=1))
    client = Mistral(api_key=MISTRAL_API_KEY)
    messages: list[dict[str, Any]] = [
        {"role": "system",
         "content": system_prompt(request.language) + TRANSLATION_ADDON},
        {"role": "user", "content": numbered},
    ]
    try:
        resp = await client.chat.complete_async(
            model=CHAT_MODEL, messages=messages,
            response_format=_TRANSLATE_RESPONSE_FORMAT)
    except Exception as err:
        log.exception("translation failed")
        raise HTTPException(
            status_code=502,
            detail=f"Mistral-API-Fehler: {str(err)[:500]}",
        ) from err

    try:
        data = json.loads(resp.choices[0].message.content or "{}")
        by_number = {item["n"]: item["text"] for item in data["translations"]}
    except (json.JSONDecodeError, KeyError, TypeError):
        raise HTTPException(status_code=502, detail="Übersetzung unleserlich")

    # Segments the model skipped stay German — never lost, never empty
    translations = {segment_indices[n - 1]: text
                    for n, text in by_number.items()
                    if 1 <= n <= len(segment_indices) and text}
    return {"text": _reassemble(tokens, translations)}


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
        {"role": "system", "content": system_prompt(request.language)},
        *history,
    ]
    sources: dict[str, dict] = {}
    searches: list[dict[str, Any]] = []
    # Keep the answer language visible right before every model round:
    # the German tool results easily drown out the system prompt otherwise.
    reminder = language_reminder(request.language)

    def ensure_reminder() -> None:
        if reminder and messages[-1] != {"role": "system", "content": reminder}:
            messages.append({"role": "system", "content": reminder})

    for _ in range(MAX_TOOL_ROUNDS):
        ensure_reminder()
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
    ensure_reminder()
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
