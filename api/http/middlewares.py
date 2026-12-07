"""HTTP middleware factories: cache revalidation for the dashboard and
tracking of search requests in the SQLite request log.

Single responsibility: cross-cutting request/response concerns. The
middlewares are created by factories so they receive their
configuration (paths, database location) from the composition root
instead of reading it from globals.
"""

from __future__ import annotations

import time
from pathlib import Path

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from ..stats import tracking

# Paths that must be revalidated by the browser on every load
NO_CACHE_PATHS = ("", "/stats", "/stats/queries", "/style.css", "/stats.js")


def create_revalidation_middleware(paths: tuple[str, ...] = NO_CACHE_PATHS):
    """The dashboard, its assets and the JSON endpoint send no validator
    headers by default, so browsers heuristically cache them and show
    stale statistics. Force revalidation on every load."""
    async def revalidate_dashboard(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path.rstrip("/")
        if request.method in ("GET", "HEAD") and path in paths:
            response.headers["Cache-Control"] = "no-cache"
        return response
    return revalidate_dashboard


def create_tracking_middleware(stats_db_path: Path):
    """Log every POST /search for the statistics dashboard: query, mode,
    hit count (stashed on request.state by the endpoint), duration and
    HTTP status. Tracking must never break the search itself."""
    async def track_search_requests(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        if request.method == "POST" and request.url.path.rstrip("/") == "/search":
            user_agent = (request.headers.get("user-agent") or "").lower()
            # The web frontend calls from the browser, the MCP server (used
            # by the Flenski chat) from Python
            client = "web" if "mozilla" in user_agent else "mcp"
            try:
                await run_in_threadpool(
                    tracking.record, stats_db_path,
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
    return track_search_requests
