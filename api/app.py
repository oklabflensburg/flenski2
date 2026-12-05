#!/usr/bin/env python3
"""
API for controlling Qdrant (council information system Flensburg).

Endpoints:
  GET  /health  - status of this API and of the Qdrant instance
  POST /search - hybrid search (dense + sparse, RRF fusion) over the
                 ingested council documents

Run locally:
  uvicorn api.app:app --reload        # from the project directory
  or in the container: uvicorn app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.error
import urllib.request
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from mistralai.client import Mistral
from pydantic import BaseModel, Field

QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
QDRANT_COLLECTION = os.environ.get("QDRANT_COLLECTION", "documents")
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "")
MISTRAL_EMBED_MODEL = os.environ.get("MISTRAL_EMBED_MODEL", "mistral-embed")
BM25_LANGUAGE = os.environ.get("BM25_LANGUAGE", "german")
# Behind a reverse proxy that serves the API under a path prefix
# (e.g. https://flenski.hendrikgoebel.de/api) set API_ROOT_PATH=/api
API_ROOT_PATH = os.environ.get("API_ROOT_PATH", "")

app = FastAPI(
    title="Ratsinfo API",
    description="Control API for Qdrant (council meeting documents of the city of Flensburg)",
    version="0.3.0",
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


@app.post("/search", tags=["search"])
def search(request: SearchRequest) -> dict:
    """
    Search over the ingested council documents.

    Modes: 'hybrid' (dense + sparse prefetch with RRF fusion, default),
    'lexical' (BM25 sparse only) and 'semantic' (dense only).
    Optional payload filters: committee, type, meeting date range.

    Returns 404 when the collection is missing, 502 on upstream errors.
    """
    base = f"{QDRANT_URL}/collections/{QDRANT_COLLECTION}"
    qdrant_filter = build_qdrant_filter(request.filters)
    # With an active recency boost, fetch more candidates and re-rank in the API
    boosted = request.recency_boost > 0
    fetch_limit = min(request.limit * 5, 200) if boosted else request.limit
    prefetch_limit = max(fetch_limit * 4, 20)

    # Sparse query vector (BM25 term frequencies, IDF comes from Qdrant)
    # - needed for 'hybrid' and 'lexical'
    sparse_vector = None
    if request.mode in ("hybrid", "lexical"):
        try:
            sparse = next(get_bm25_model().query_embed(request.query))
            sparse_vector = {"indices": sparse.indices.tolist(), "values": sparse.values.tolist()}
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"BM25 embedding error: {err}") from err

    # Dense query vector (Mistral) - needed for 'hybrid' and 'semantic'
    dense_vector = None
    if request.mode in ("hybrid", "semantic"):
        try:
            response = get_mistral_client().embeddings.create(
                model=MISTRAL_EMBED_MODEL, inputs=[request.query])
            dense_vector = response.data[0].embedding
        except Exception as err:
            raise HTTPException(status_code=502, detail=f"Mistral embedding error: {err}") from err

    # Build the query for the selected mode
    if request.mode == "hybrid":
        query_body: dict = {
            "prefetch": [
                {"query": dense_vector, "using": "default", "limit": prefetch_limit,
                 **({"filter": qdrant_filter} if qdrant_filter else {})},
                {"query": sparse_vector, "using": "sparse", "limit": prefetch_limit,
                 **({"filter": qdrant_filter} if qdrant_filter else {})},
            ],
            "query": {"fusion": "rrf"},
        }
    elif request.mode == "lexical":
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
        apply_recency_boost(hits, request.recency_boost, dt.date.today())
        hits.sort(key=lambda hit: hit["score"], reverse=True)
        hits = hits[:request.limit]

    return {
        "query": request.query,
        "mode": request.mode,
        "limit": request.limit,
        "recency_boost": request.recency_boost,
        "filters": request.filters.model_dump(exclude_none=True) or None,
        "count": len(hits),
        "results": hits,
    }
