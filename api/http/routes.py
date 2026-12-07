"""HTTP layer: the API endpoints as thin controllers.

Each router is created by a factory that receives the services it
needs (dependency injection) - routes contain no business logic, they
translate between HTTP and the service layer and map service
exceptions to HTTP status codes.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, Response

from ..stats import tracking
from ..search.embeddings import EmbeddingError
from ..stats.index_stats import IndexStats
from ..search.qdrant_client import (CollectionMissingError, QdrantClient,
                            QdrantQueryError, QdrantUnavailableError)
from ..schemas import SearchRequest, TrackItem
from ..search.searching import SearchService


def create_health_router(qdrant: QdrantClient) -> APIRouter:
    router = APIRouter()

    @router.get("/health", tags=["system"])
    def health(response: Response) -> dict:
        """
        Health check: status of this API and of the Qdrant instance.

        Returns 200 if the API and Qdrant are reachable,
        503 if Qdrant is not reachable.
        """
        qdrant_status = qdrant.health()
        body = {
            "status": "ok" if qdrant_status["status"] == "up" else "degraded",
            "api": "up",
            "qdrant": qdrant_status,
        }
        if qdrant_status["status"] != "up":
            response.status_code = 503
        return body

    return router


def create_search_router(service: SearchService) -> APIRouter:
    router = APIRouter()

    @router.post("/search", tags=["search"])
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
        try:
            result = service.search(search_request)
        except EmbeddingError as err:
            raise HTTPException(status_code=502, detail=str(err)) from err
        except QdrantUnavailableError as err:
            raise HTTPException(status_code=502,
                                detail=f"Qdrant not reachable: {err}") from err
        except CollectionMissingError as err:
            raise HTTPException(status_code=404,
                                detail=f"{err}. Run 'make collection' and "
                                       "'make ingest' first.") from err
        except QdrantQueryError as err:
            raise HTTPException(status_code=502,
                                detail=f"Qdrant query error: {err}") from err
        http_request.state.stat_tokens = result.prompt_tokens
        http_request.state.stat_results = len(result.hits)
        return {
            "query": search_request.query,
            "mode": search_request.mode,
            "limit": search_request.limit,
            "recency_boost": search_request.recency_boost,
            "filters": search_request.filters.model_dump(exclude_none=True) or None,
            "count": len(result.hits),
            "results": result.hits,
        }

    return router


def create_stats_router(qdrant: QdrantClient, index_stats: IndexStats,
                        stats_db_path: Path) -> APIRouter:
    router = APIRouter()

    @router.post("/stats/track", tags=["system"])
    def stats_track(item: TrackItem) -> dict:
        """Record a request of another service in the request log
        (used by the Flenski chat service and the ingest pipeline)."""
        tracking.record(
            stats_db_path,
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

    @router.get("/stats", tags=["system"])
    def stats() -> dict:
        """
        Statistics for the dashboard: indexed documents and their time
        period, ingest pipeline status, a live Qdrant point count and the
        tracked requests - searches, chat turns and ingest runs - with
        totals, token usage, per-day counts of the last 14 days, and the
        most recent requests.
        """
        data = index_stats.stats()
        data["index"]["qdrant"] = {
            **qdrant.health(),
            "points_count": qdrant.points_count(),
        }
        try:
            data["requests"] = tracking.request_stats(stats_db_path)
        except (sqlite3.Error, OSError):
            data["requests"] = tracking.EMPTY_STATS
        data["generated_at"] = tracking.now_utc()
        return data

    @router.get("/stats/queries", tags=["system"])
    def stats_queries(page: int = Query(default=1, ge=1),
                      per_page: int = Query(default=25, ge=1, le=200)) -> dict:
        """
        All tracked requests (searches, chat turns, ingest runs) with
        pagination, newest first - one page of the request log that also
        feeds the 'recent' block of GET /stats.
        """
        try:
            return tracking.list_requests(stats_db_path, page=page, per_page=per_page)
        except (sqlite3.Error, OSError) as err:
            raise HTTPException(status_code=503,
                                detail=f"Request log unavailable: {err}") from err

    return router
