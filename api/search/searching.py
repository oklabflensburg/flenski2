"""Search orchestration: embedding selection, mode-specific Qdrant query
construction, hit shaping and re-ranking.

SearchService composes the collaborators it was given (Qdrant client,
dense and sparse embedders) and depends only on their interfaces - it
knows neither HTTP details nor which vendors produce the vectors
(dependency inversion). New search modes extend `_MODE_QUERIES` without
touching the service (open/closed).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from .embeddings import DenseEmbedder, DenseEmbedding, SparseEmbedder
from .filtering import RecencyBooster, build_qdrant_filter
from .qdrant_client import QdrantClient
from ..schemas import SearchRequest

# With an active recency boost more candidates are fetched and
# re-ranked in the API
CANDIDATE_FACTOR = 5
MAX_CANDIDATES = 200
PREFETCH_FACTOR = 4
PREFETCH_MIN = 20


@dataclass(frozen=True)
class SearchResult:
    """Shaped hits of one search plus the prompt token usage of the
    query embedding (None for lexical-only searches)."""

    hits: list[dict[str, Any]]
    prompt_tokens: int | None


def build_query_body(mode: str, dense: DenseEmbedding | None,
                     sparse: dict | None, qdrant_filter: dict | None,
                     fetch_limit: int, prefetch_limit: int) -> dict:
    """Build the Qdrant query body for the selected mode."""
    filter_clause = {"filter": qdrant_filter} if qdrant_filter else {}
    if mode == "hybrid":
        body = {
            "prefetch": [
                {"query": dense.vector, "using": "default",
                 "limit": prefetch_limit, **filter_clause},
                {"query": sparse, "using": "sparse",
                 "limit": prefetch_limit, **filter_clause},
            ],
            "query": {"fusion": "rrf"},
        }
    elif mode == "lexical":
        body = {"query": sparse, "using": "sparse"}
    else:  # semantic
        body = {"query": dense.vector, "using": "default"}
    body.update({
        "limit": fetch_limit,
        "with_payload": True,
        **filter_clause,
    })
    return body


def map_hit(point: dict[str, Any]) -> dict[str, Any]:
    """Project a raw Qdrant point onto the public hit format."""
    payload = point.get("payload", {})
    return {
        "score": point.get("score"),
        "text": payload.get("text"),
        "chunk_index": payload.get("chunk_index"),
        "document_url": payload.get("document_url"),
        "filename": payload.get("filename"),
        "title": payload.get("title"),
        "type": payload.get("type"),
        "found_in": payload.get("found_in", []),
    }


class SearchService:
    """Runs one search end to end: embed the query, build the
    mode-specific Qdrant query, execute it, shape and re-rank the hits."""

    def __init__(self, qdrant: QdrantClient, dense: DenseEmbedder,
                 sparse: SparseEmbedder) -> None:
        self._qdrant = qdrant
        self._dense = dense
        self._sparse = sparse
        self._booster = RecencyBooster()

    def search(self, request: SearchRequest) -> SearchResult:
        qdrant_filter = build_qdrant_filter(request.filters)
        boosted = request.recency_boost > 0
        fetch_limit = (min(request.limit * CANDIDATE_FACTOR, MAX_CANDIDATES)
                       if boosted else request.limit)
        prefetch_limit = max(fetch_limit * PREFETCH_FACTOR, PREFETCH_MIN)

        dense: DenseEmbedding | None = None
        sparse: dict | None = None
        if request.mode in ("hybrid", "lexical"):
            sparse = self._sparse.embed_query(request.query)
        if request.mode in ("hybrid", "semantic"):
            dense = self._dense.embed_query(request.query)

        query_body = build_query_body(request.mode, dense, sparse,
                                      qdrant_filter, fetch_limit, prefetch_limit)
        points = self._qdrant.query_points(query_body)
        hits = [map_hit(point) for point in points]
        if boosted:
            hits = self._booster.rerank(hits, request.recency_boost,
                                       request.limit, dt.date.today())
        return SearchResult(hits=hits,
                            prompt_tokens=dense.prompt_tokens if dense else None)
