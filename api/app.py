#!/usr/bin/env python3
"""
API for controlling Qdrant (council information system Flensburg).

Endpoints:
  GET  /health  - status of this API and of the Qdrant instance
  POST /search - hybrid search (dense + sparse, RRF fusion) over the
                 ingested council documents
  POST /digest - RSS digest pipeline (research + translations): all
                 Mistral requests for the digests happen here; the rss
                 cron job (scripts/generate_rss.py) only calls this
                 endpoint and renders/writes the feed files
  GET  /stats   - statistics: indexed documents, ingest pipeline and
                 tracked search/chat requests (JSON)
  POST /stats/track - record a request of another service (used by the
                 Flenski chat service to report chat turns)
  GET  /        - statistics dashboard (static frontend in ./static)

Every POST /search and every reported chat turn is logged in a small
SQLite database (DATA_DIR/stats.db); GET /stats aggregates that log
together with the ingest state and a live Qdrant point count.

This module is the composition root: it reads the settings, constructs
the services (Qdrant client, embedding providers, search service,
index statistics), wires them into the routers and middleware and
mounts the static dashboard. The single responsibilities live in the
subpackages:

  config.py       settings from the environment
  schemas.py      request models (public API contract)
  digest.py       the RSS digest pipeline (POST /digest): research with
                  the chat model over the same search as /search, plus
                  the translations into the publish languages
  search/         the search pipeline: qdrant_client.py (Qdrant REST),
                  embeddings.py (dense + sparse providers),
                  filtering.py (filters, recency boost),
                  searching.py (SearchService orchestration)
  stats/          index_stats.py (pipeline statistics) and
                  tracking.py (SQLite request log)
  http/           routes.py (endpoints) and middlewares.py
                  (cache revalidation, search tracking)

Run locally:
  uvicorn api.app:app --reload        # from the project directory
  or in the container: uvicorn api.app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.staticfiles import StaticFiles

from .config import Settings
from .http.middlewares import (create_revalidation_middleware,
                               create_tracking_middleware)
from .http.routes import (create_digest_router, create_health_router,
                          create_search_router, create_stats_router)
from .search.embeddings import DenseEmbedder, SparseEmbedder
from .search.qdrant_client import QdrantClient
from .search.searching import SearchService
from .stats.index_stats import IndexStats


def create_app(settings: Settings | None = None) -> FastAPI:
    """Compose the application: settings, services, routes, middleware."""
    settings = settings or Settings.from_env()

    app = FastAPI(
        title="Ratsinfo API",
        description="Control API for Qdrant (council meeting documents of the city of Flensburg)",
        version="0.4.0",
        root_path=settings.api_root_path,
    )

    # The frontend (web service) calls the API from another origin
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Registration order matters: the revalidation middleware runs
    # inside the tracking middleware, so tracked durations include it
    app.middleware("http")(create_revalidation_middleware())
    app.middleware("http")(create_tracking_middleware(settings.stats_db_path))

    qdrant = QdrantClient(settings.qdrant_url, settings.qdrant_collection)
    search_service = SearchService(
        qdrant=qdrant,
        dense=DenseEmbedder(settings.mistral_api_key, settings.mistral_embed_model),
        sparse=SparseEmbedder(settings.bm25_language),
    )
    index_stats = IndexStats(
        documents_path=settings.documents_path,
        ingest_state_path=settings.ingest_state_path,
        pdf_cache_dir=settings.pdf_cache_dir,
        index_cache_path=settings.index_cache_path,
    )

    app.include_router(create_health_router(qdrant))
    app.include_router(create_search_router(search_service))
    app.include_router(create_stats_router(qdrant, index_stats,
                                           settings.stats_db_path))
    # Digest pipeline (research + translations): all Mistral requests
    # for the RSS digests happen on the API side; the rss cron job is a
    # thin HTTP client of this endpoint
    app.include_router(create_digest_router(
        search_service, settings.mistral_api_key, settings.chat_model,
        settings.digest_auth_token))

    # Statistics dashboard (must be mounted after the API routes)
    app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent / "static",
                               html=True), name="static")
    return app


app = create_app()
