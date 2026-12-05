#!/usr/bin/env python3
"""
Show an ingest summary: documents scraped, downloaded and stored in Qdrant.

Counts come from the local files only (documents export, PDF cache,
ingest state); a live point count from the Qdrant collection is added
when the API is reachable, so the summary also works while the stack
is down.

Usage (host):
  python3 scripts/summary.py
  make summary
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

DOCUMENTS_PATH_DEFAULT = "data/documents.json"
STATE_PATH = "data/ingest_state.json"
PDF_CACHE_DIR = "data/pdf_cache"


def load_json(path: str, default):
    """Load a JSON file, return `default` when missing or broken."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def qdrant_points() -> int | None:
    """Live point count from Qdrant, None when unreachable."""
    url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    collection = os.environ.get("QDRANT_COLLECTION", "documents")
    try:
        with urllib.request.urlopen(f"{url}/collections/{collection}", timeout=5) as resp:
            data = json.loads(resp.read())
        return data["result"]["points_count"]
    except (urllib.error.URLError, KeyError, ValueError):
        return None


def main() -> None:
    documents_path = os.environ.get("DOCUMENTS_PATH", DOCUMENTS_PATH_DEFAULT)
    documents = load_json(documents_path, {}).get("documents", [])
    state: dict = load_json(STATE_PATH, {})
    cached = (os.listdir(PDF_CACHE_DIR) if os.path.isdir(PDF_CACHE_DIR) else [])

    urls = {doc.get("url") for doc in documents if doc.get("url")}
    ingested = [v for v in state.values() if v.get("note") != "no text"]
    no_text = [v for v in state.values() if v.get("note") == "no text"]
    chunks = sum(v.get("chunks", 0) for v in state.values())
    pending = len(urls - set(state))
    timestamps = [v.get("ingested_at", "") for v in state.values()]
    last_ingest = max(timestamps) if timestamps else None

    print("Ingest summary")
    print(f"  Documents in export ({os.path.relpath(documents_path)}): {len(documents)}")
    print(f"  PDFs downloaded (cache):                        {len(cached)}")
    print(f"  Documents in Qdrant (ingest state):             {len(ingested)}")
    print(f"  Chunks in Qdrant:                               {chunks}")
    if no_text:
        print(f"  Skipped as no-text (scanned PDFs):              {len(no_text)}")
    print(f"  Not ingested yet:                               {pending}")
    if last_ingest:
        print(f"  Last ingest:                                    {last_ingest}")

    points = qdrant_points()
    if points is None:
        print("  Live Qdrant point count:                        (Qdrant not reachable)")
    else:
        marker = "" if points == chunks else f"  (state says {chunks})"
        print(f"  Live Qdrant point count:                        {points}{marker}")


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
