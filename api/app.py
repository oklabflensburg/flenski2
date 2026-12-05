#!/usr/bin/env python3
"""
API for controlling Qdrant (council information system Flensburg).

Endpoints:
  GET  /health  - status of this API and of the Qdrant instance
  POST /search - hybrid search (dense + sparse, RRF fusion) over the
                 ingested council documents
  GET  /stats   - statistics: indexed documents, ingest pipeline and
                 tracked search/chat requests (JSON)
  POST /stats/track - record a request of another service (used by the
                 Flenski chat service to report chat turns)
  GET  /        - statistics dashboard (static frontend in ./static)

Every POST /search and every reported chat turn is logged in a small
SQLite database (DATA_DIR/stats.db); GET /stats aggregates that log
together with the ingest state and a live Qdrant point count.

Run locally:
  uvicorn api.app:app --reload        # from the project directory
  or in the container: uvicorn app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from mistralai.client import Mistral
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.staticfiles import StaticFiles

try:
    import tracking  # inside the container (app.py lives at /app)
except ImportError:  # locally: uvicorn api.app:app from the project root
    import api.tracking as tracking

QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
QDRANT_COLLECTION = os.environ.get("QDRANT_COLLECTION", "documents")
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "")
MISTRAL_EMBED_MODEL = os.environ.get("MISTRAL_EMBED_MODEL", "mistral-embed")
BM25_LANGUAGE = os.environ.get("BM25_LANGUAGE", "german")
# Directory with the scraper export and ingest state (mounted into the
# container); also holds the SQLite request log for the statistics
DATA_DIR = os.environ.get("DATA_DIR", "data")
STATS_DB_PATH = os.path.join(DATA_DIR, "stats.db")
# Behind a reverse proxy that serves the API under a path prefix
# (e.g. https://flenski.hendrikgoebel.de/api) set API_ROOT_PATH=/api
API_ROOT_PATH = os.environ.get("API_ROOT_PATH", "")

app = FastAPI(
    title="Ratsinfo API",
    description="Control API for Qdrant (council meeting documents of the city of Flensburg)",
    version="0.4.0",
    root_path=API_ROOT_PATH,
)

# The frontend (web service) calls the API from another origin
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Lazy singletons (the BM25 model downloads its config on first use)
_mistral_client: Mistral | None = None
_bm25_model = None


def qdrant_request(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    """Send a request to the Qdrant REST API, return (status code, JSON body)."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read()
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read())
        except json.JSONDecodeError:
            return err.code, {}


def get_mistral_client() -> Mistral:
    global _mistral_client
    if _mistral_client is None:
        if not MISTRAL_API_KEY:
            raise RuntimeError("MISTRAL_API_KEY is not set")
        _mistral_client = Mistral(api_key=MISTRAL_API_KEY)
    return _mistral_client


def get_bm25_model():
    global _bm25_model
    if _bm25_model is None:
        from fastembed import SparseTextEmbedding
        _bm25_model = SparseTextEmbedding(
            model_name="Qdrant/bm25",
            language=BM25_LANGUAGE,
        )
    return _bm25_model


def qdrant_health() -> dict:
    """Ping the Qdrant instance and return version information."""
    try:
        status, body = qdrant_request("GET", QDRANT_URL)
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        return {
            "status": "up",
            "version": body.get("version"),
        }
    except (urllib.error.URLError, RuntimeError, json.JSONDecodeError) as err:
        return {
            "status": "down",
            "url": QDRANT_URL,
            "error": str(err),
        }


def qdrant_points_count() -> int | None:
    """Live point count of the collection, None when unreachable."""
    try:
        status, body = qdrant_request(
            "GET", f"{QDRANT_URL}/collections/{QDRANT_COLLECTION}")
        if status != 200:
            return None
        return body.get("result", {}).get("points_count")
    except (urllib.error.URLError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------------------
# Statistics: ingest/pipeline numbers from the data directory (cached by
# file mtime - the scraper and the ingest update exactly those files)
# ---------------------------------------------------------------------------

_index_cache: dict | None = None
_index_cache_key: tuple | None = None


def load_json_file(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def file_mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def index_stats() -> dict:
    """Index and pipeline statistics from the scraper export
    (documents.json) and the ingest state (ingest_state.json), joined by
    document URL. Cached until one of the two files changes."""
    global _index_cache, _index_cache_key
    documents_path = os.path.join(DATA_DIR, "documents.json")
    state_path = os.path.join(DATA_DIR, "ingest_state.json")
    cache_key = (file_mtime(documents_path), file_mtime(state_path))
    if _index_cache is not None and cache_key == _index_cache_key:
        return _index_cache

    export = load_json_file(documents_path) or {}
    documents: list[dict] = export.get("documents", [])
    state: dict = load_json_file(state_path) or {}

    doc_by_url = {doc.get("url"): doc for doc in documents if doc.get("url")}
    ingested_urls = {url for url, entry in state.items()
                     if entry.get("note") != "no text"}
    no_text = len(state) - len(ingested_urls)
    chunks = sum(entry.get("chunks", 0) for entry in state.values())
    pending = len(set(doc_by_url) - set(state))
    timestamps = [entry.get("ingested_at") for entry in state.values()
                  if entry.get("ingested_at")]
    last_ingest = max(timestamps) if timestamps else None

    by_month: Counter = Counter()
    by_type: Counter = Counter()
    by_committee: Counter = Counter()
    meetings: set[str] = set()
    dates: list[str] = []
    for url in ingested_urls:
        doc = doc_by_url.get(url)
        if not doc:
            continue
        if doc.get("type"):
            by_type[doc["type"]] += 1
        found_in = doc.get("found_in") or []
        doc_dates = [ctx.get("meeting_date") for ctx in found_in
                     if ctx.get("meeting_date")]
        if doc_dates:
            first = min(doc_dates)
            dates.append(first)
            by_month[first[:7]] += 1
        for ctx in found_in:
            if ctx.get("committee"):
                by_committee[ctx["committee"]] += 1
            if ctx.get("meeting_title"):
                meetings.add(ctx["meeting_title"])

    pdf_cache_dir = os.path.join(DATA_DIR, "pdf_cache")
    cache_files = set(os.listdir(pdf_cache_dir)) if os.path.isdir(pdf_cache_dir) else set()
    pdfs_cached = len(cache_files)

    # Map cache files back to export URLs (cache name = sha1(url).pdf, same
    # scheme as scripts/ingest.py) to see which documents are downloaded
    # but not ingested yet
    hash_to_url = {hashlib.sha1(url.encode()).hexdigest() + ".pdf": url
                   for url in doc_by_url}
    downloaded_urls = {hash_to_url[name] for name in cache_files
                       if name in hash_to_url}
    downloaded_pending = len(downloaded_urls - set(state))

    result = {
        "index": {
            "documents": len(ingested_urls),
            "chunks": chunks,
            "meetings": len(meetings),
            "period": ({"from": min(dates), "to": max(dates)} if dates else None),
            "last_ingest": last_ingest,
            "by_month": [{"month": month, "documents": count}
                         for month, count in sorted(by_month.items())],
            "by_type": dict(by_type.most_common()),
            "by_committee": dict(by_committee.most_common()),
        },
        "pipeline": {
            "scraped_at": export.get("scraped_at"),
            "scrape_period": export.get("period"),
            "meetings_scraped": export.get("meeting_count"),
            "documents_scraped": export.get("document_count") or len(documents),
            "pdfs_cached": pdfs_cached,
            "downloaded": len(downloaded_urls),
            "downloaded_pending": downloaded_pending,
            "pending": pending,
            "no_text": no_text,
        },
    }
    _index_cache, _index_cache_key = result, cache_key
    return result


class SearchFilters(BaseModel):
    """Payload filters applied to the search. Each field accepts one value or
    a list of values (values within one field are OR-combined)."""
    committee: str | list[str] | None = Field(default=None, description="Committee/body name(s) (found_in.committee)")
    type: str | list[str] | None = Field(default=None, description="Document type(s), e.g. 'resolution draft'")
    date_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                                  description="Earliest meeting date (YYYY-MM-DD)")
    date_to: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                                description="Latest meeting date (YYYY-MM-DD)")

    def is_empty(self) -> bool:
        return not (self.committee or self.type or self.date_from or self.date_to)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000, description="Search query text")
    limit: int = Field(default=10, ge=1, le=100, description="Maximum number of hits")
    mode: str = Field(default="hybrid", pattern="^(hybrid|lexical|semantic)$",
                      description="Search mode: hybrid (dense + sparse, RRF), "
                                   "lexical (sparse/BM25 only) or semantic (dense only)")
    filters: SearchFilters = Field(default=SearchFilters(), description="Payload filters")
    recency_boost: float = Field(default=0.0, ge=0.0, le=1.0,
                                 description="Boost newer documents: 0 = off, 1 = maximum. "
                                             "The newest meeting date of each hit is weighted "
                                             "with an exponential decay (90-day half-life) and "
                                             "the score is multiplied by (1 + boost * factor)")


def _as_list(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def build_qdrant_filter(filters: SearchFilters) -> dict | None:
    """Translate the search filters into a Qdrant payload filter.

    Committee and meeting date live inside the found_in array of meeting
    contexts, so they use Qdrant's `nested` condition (dot notation does not
    match through arrays of objects). Multiple values within one field are
    OR-combined."""
    committees = _as_list(filters.committee)
    types = _as_list(filters.type)
    if not committees and not types and not filters.date_from and not filters.date_to:
        return None
    must = []
    if committees:
        must.append({
            "nested": {
                "key": "found_in",
                "filter": {"should": [{"key": "committee", "match": {"value": c}}
                                       for c in committees]},
            }
        })
    if types:
        must.append({"should": [{"key": "type", "match": {"value": t}} for t in types]})
    if filters.date_from or filters.date_to:
        range_clause: dict[str, str] = {}
        if filters.date_from:
            range_clause["gte"] = filters.date_from
        if filters.date_to:
            range_clause["lte"] = filters.date_to
        must.append({
            "nested": {
                "key": "found_in",
                "filter": {"must": [{"key": "meeting_date", "range": range_clause}]},
            }
        })
    return {"must": must}


RECENCY_HALF_LIFE_DAYS = 90


def apply_recency_boost(hits: list[dict], boost: float, today: dt.date) -> None:
    """Multiply each hit's score by (1 + boost * 2^(-age/90)) based on the
    newest meeting date in its found_in contexts (in place)."""
    for hit in hits:
        hit["base_score"] = hit["score"]
        dates = [ctx.get("meeting_date") for ctx in hit.get("found_in", [])]
        dates = [d for d in dates if d]
        factor = 0.0
        if dates:
            newest = max(dt.date.fromisoformat(d) for d in dates)
            age_days = max((today - newest).days, 0)
            factor = 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)
        hit["score"] = hit["score"] * (1 + boost * factor)


@app.get("/health", tags=["system"])
def health(response: Response) -> dict:
    """
    Health check: status of this API and of the Qdrant instance.

    Returns 200 if the API and Qdrant are reachable,
    503 if Qdrant is not reachable.
    """
    qdrant = qdrant_health()
    body = {
        "status": "ok" if qdrant["status"] == "up" else "degraded",
        "api": "up",
        "qdrant": qdrant,
    }
    if qdrant["status"] != "up":
        response.status_code = 503
    return body


@app.middleware("http")
async def revalidate_dashboard(request: Request, call_next):
    """The dashboard, its assets and the JSON endpoint send no validator
    headers by default, so browsers heuristically cache them and show
    stale statistics. Force revalidation on every load."""
    response = await call_next(request)
    path = request.url.path.rstrip("/")
    if request.method in ("GET", "HEAD") and path in ("", "/stats", "/style.css", "/stats.js"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.middleware("http")
async def track_search_requests(request: Request, call_next):
    """Log every POST /search for the statistics dashboard: query, mode,
    hit count (stashed on request.state by the endpoint), duration and
    HTTP status. Tracking must never break the search itself."""
    start = time.perf_counter()
    response = await call_next(request)
    if request.method == "POST" and request.url.path.rstrip("/") == "/search":
        user_agent = (request.headers.get("user-agent") or "").lower()
        # The web frontend calls from the browser, the MCP server (used by
        # the Flenski chat) from Python
        client = "web" if "mozilla" in user_agent else "mcp"
        try:
            await run_in_threadpool(
                tracking.record, STATS_DB_PATH,
                kind="search",
                client=client,
                status=response.status_code,
                duration_ms=round((time.perf_counter() - start) * 1000),
                query=getattr(request.state, "stat_query", None),
                mode=getattr(request.state, "stat_mode", None),
                results=getattr(request.state, "stat_results", None),
                tokens_prompt=getattr(request.state, "stat_tokens", None),
            )
        except Exception:  # noqa: BLE001 - statistics are best effort
            pass
    return response


@app.post("/search", tags=["search"])
def search(search_request: SearchRequest, http_request: Request) -> dict:
    """
    Search over the ingested council documents.

    Modes: 'hybrid' (dense + sparse prefetch with RRF fusion, default),
    'lexical' (BM25 sparse only) and 'semantic' (dense only).
    Optional payload filters: committee, type, meeting date range.

    Returns 404 when the collection is missing, 502 on upstream errors.
    """
    # Metadata for the request log (read by the tracking middleware)
    http_request.state.stat_query = search_request.query
    http_request.state.stat_mode = search_request.mode
    base = f"{QDRANT_URL}/collections/{QDRANT_COLLECTION}"
    qdrant_filter = build_qdrant_filter(search_request.filters)
    # With an active recency boost, fetch more candidates and re-rank in the API
    boosted = search_request.recency_boost > 0
    fetch_limit = min(search_request.limit * 5, 200) if boosted else search_request.limit
    prefetch_limit = max(fetch_limit * 4, 20)

    # Sparse query vector (BM25 term frequencies, IDF comes from Qdrant)
    # - needed for 'hybrid' and 'lexical'
    sparse_vector = None
    if search_request.mode in ("hybrid", "lexical"):
        try:
            sparse = next(get_bm25_model().query_embed(search_request.query))
            sparse_vector = {"indices": sparse.indices.tolist(), "values": sparse.values.tolist()}
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"BM25 embedding error: {err}") from err

    # Dense query vector (Mistral) - needed for 'hybrid' and 'semantic'
    dense_vector = None
    if search_request.mode in ("hybrid", "semantic"):
        try:
            response = get_mistral_client().embeddings.create(
                model=MISTRAL_EMBED_MODEL, inputs=[search_request.query])
            dense_vector = response.data[0].embedding
            # Token usage of the query embedding, for the request log
            http_request.state.stat_tokens = getattr(
                getattr(response, "usage", None), "prompt_tokens", None)
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"Mistral embedding error: {err}") from err

    # Build the query for the selected mode
    if search_request.mode == "hybrid":
        query_body: dict = {
            "prefetch": [
                {"query": dense_vector, "using": "default", "limit": prefetch_limit,
                 **({"filter": qdrant_filter} if qdrant_filter else {})},
                {"query": sparse_vector, "using": "sparse", "limit": prefetch_limit,
                 **({"filter": qdrant_filter} if qdrant_filter else {})},
            ],
            "query": {"fusion": "rrf"},
        }
    elif search_request.mode == "lexical":
        query_body = {"query": sparse_vector, "using": "sparse"}
    else:  # semantic
        query_body = {"query": dense_vector, "using": "default"}

    query_body.update({
        "limit": fetch_limit,
        "with_payload": True,
        **({"filter": qdrant_filter} if qdrant_filter else {}),
    })

    try:
        status, body = qdrant_request("POST", f"{base}/points/query", query_body)
    except urllib.error.URLError as err:
        raise HTTPException(status_code=502, detail=f"Qdrant not reachable: {err}") from err
    if status == 404:
        raise HTTPException(status_code=404,
                             detail=f"Collection '{QDRANT_COLLECTION}' is missing. Run 'make collection' and 'make ingest' first.")
    if status not in (200, 201):
        raise HTTPException(status_code=502, detail=f"Qdrant query error: HTTP {status} {body}")

    hits: list[dict[str, Any]] = []
    for point in body.get("result", {}).get("points", []):
        payload = point.get("payload", {})
        hits.append({
            "score": point.get("score"),
            "text": payload.get("text"),
            "chunk_index": payload.get("chunk_index"),
            "document_url": payload.get("document_url"),
            "filename": payload.get("filename"),
            "title": payload.get("title"),
            "type": payload.get("type"),
            "found_in": payload.get("found_in", []),
        })

    # Recency boost: re-rank the candidates by boosted score, then cut to limit
    if boosted:
        apply_recency_boost(hits, search_request.recency_boost, dt.date.today())
        hits.sort(key=lambda hit: hit["score"], reverse=True)
        hits = hits[:search_request.limit]

    http_request.state.stat_results = len(hits)
    return {
        "query": search_request.query,
        "mode": search_request.mode,
        "limit": search_request.limit,
        "recency_boost": search_request.recency_boost,
        "filters": search_request.filters.model_dump(exclude_none=True) or None,
        "count": len(hits),
        "results": hits,
    }


class TrackItem(BaseModel):
    """Report of a request handled by another service (Flenski chat,
    ingest pipeline). Chat questions themselves are not transmitted -
    only that a chat turn happened, its duration, how many tool searches
    it triggered and the Mistral token usage it caused."""
    kind: str = Field(pattern="^(chat|ingest)$", description="Request type: 'chat' or 'ingest'")
    status: int = Field(default=200, description="HTTP status of the chat turn / ingest run")
    duration_ms: int | None = Field(default=None, ge=0, description="Duration in milliseconds")
    results: int | None = Field(default=None, ge=0, description="Chat: number of tool searches. Ingest: number of processed documents")
    query: str | None = Field(default=None, max_length=200, description="Short description (ingest run summary)")
    tokens_prompt: int | None = Field(default=None, ge=0, description="Mistral prompt tokens used")
    tokens_completion: int | None = Field(default=None, ge=0, description="Mistral completion tokens used")


@app.post("/stats/track", tags=["system"])
def stats_track(item: TrackItem) -> dict:
    """Record a request of another service in the request log
    (used by the Flenski chat service and the ingest pipeline)."""
    tracking.record(
        STATS_DB_PATH,
        kind=item.kind,
        client=item.kind,
        status=item.status,
        duration_ms=item.duration_ms,
        query=item.query,
        results=item.results,
        tokens_prompt=item.tokens_prompt,
        tokens_completion=item.tokens_completion,
    )
    return {"status": "recorded"}


@app.get("/stats", tags=["system"])
def stats() -> dict:
    """
    Statistics for the dashboard: indexed documents and their time
    period, ingest pipeline status, a live Qdrant point count and the
    tracked requests - searches, chat turns and ingest runs - with
    totals, token usage, per-day counts of the last 14 days, and the
    most recent requests.
    """
    data = index_stats()
    qdrant = qdrant_health()
    data["index"]["qdrant"] = {
        **qdrant,
        "points_count": qdrant_points_count(),
    }
    try:
        data["requests"] = tracking.request_stats(STATS_DB_PATH)
    except (sqlite3.Error, OSError):
        data["requests"] = tracking.EMPTY_STATS
    data["generated_at"] = tracking.now_utc()
    return data


# Statistics dashboard (must be mounted after the API routes)
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent / "static",
                            html=True), name="static")
