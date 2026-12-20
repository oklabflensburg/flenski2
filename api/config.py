"""Application settings, read once from the environment at startup.

Single responsibility: hold every externally configurable value of the
API (Qdrant connection, embedding providers, data directory) so that no
other module reads os.environ directly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    """All runtime configuration of the API (single source of truth)."""

    qdrant_url: str
    qdrant_collection: str
    mistral_api_key: str
    mistral_embed_model: str
    # Chat model for the digest pipeline (POST /digest: research and
    # translations of the RSS digests)
    chat_model: str
    # Bearer token guarding POST /digest (empty = endpoint open, local
    # dev); the rss cron job sends it
    digest_auth_token: str
    bm25_language: str
    # Directory with the scraper export and ingest state (mounted into
    # the container); also holds the SQLite request log for /stats
    data_dir: Path
    # Behind a reverse proxy that serves the API under a path prefix
    # (e.g. https://flenski.hendrikgoebel.de/api) set API_ROOT_PATH=/api
    api_root_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            qdrant_url=os.environ.get("QDRANT_URL", "http://localhost:6333"),
            qdrant_collection=os.environ.get("QDRANT_COLLECTION", "documents"),
            mistral_api_key=os.environ.get("MISTRAL_API_KEY", ""),
            mistral_embed_model=os.environ.get("MISTRAL_EMBED_MODEL", "mistral-embed"),
            chat_model=os.environ.get("CHAT_MODEL", "mistral-small-latest"),
            digest_auth_token=os.environ.get("MCP_AUTH_TOKEN", ""),
            bm25_language=os.environ.get("BM25_LANGUAGE", "german"),
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            api_root_path=os.environ.get("API_ROOT_PATH", ""),
        )

    @property
    def stats_db_path(self) -> Path:
        return self.data_dir / "stats.db"

    @property
    def documents_path(self) -> Path:
        return self.data_dir / "documents.json"

    @property
    def ingest_state_path(self) -> Path:
        return self.data_dir / "ingest_state.json"

    @property
    def index_cache_path(self) -> Path:
        return self.data_dir / "index_stats.json"

    @property
    def pdf_cache_dir(self) -> Path:
        return self.data_dir / "pdf_cache"
