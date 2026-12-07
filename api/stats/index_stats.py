"""Index and pipeline statistics from the data directory.

Single responsibility: join the scraper export (documents.json) and the
ingest state (ingest_state.json) by document URL into the dashboard's
index/pipeline numbers. Cached by the mtime of the two source files -
the scraper and the ingest update exactly those.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any


def _load_json_file(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


class IndexStats:
    """Computes the index/pipeline statistics; stats() returns a fresh
    copy on every call so callers may extend it without poisoning the
    cache (GET /stats adds the live Qdrant numbers to it)."""

    def __init__(self, documents_path: Path, ingest_state_path: Path,
                 pdf_cache_dir: Path) -> None:
        self._documents_path = documents_path
        self._ingest_state_path = ingest_state_path
        self._pdf_cache_dir = pdf_cache_dir
        self._cache: dict | None = None
        self._cache_key: tuple | None = None

    def stats(self) -> dict:
        cache_key = (_file_mtime(self._documents_path),
                     _file_mtime(self._ingest_state_path))
        if self._cache is not None and cache_key == self._cache_key:
            return copy.deepcopy(self._cache)
        result = self._compute()
        self._cache, self._cache_key = result, cache_key
        return copy.deepcopy(result)

    def _compute(self) -> dict:
        export = _load_json_file(self._documents_path) or {}
        documents: list[dict] = export.get("documents", [])
        state: dict = _load_json_file(self._ingest_state_path) or {}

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

        cache_files = ({entry.name for entry in self._pdf_cache_dir.iterdir()}
                       if self._pdf_cache_dir.is_dir() else set())
        pdfs_cached = len(cache_files)

        # Map cache files back to export URLs (cache name = sha1(url).pdf,
        # same scheme as scripts/ingest.py) to see which documents are
        # downloaded but not ingested yet
        hash_to_url = {hashlib.sha1(url.encode()).hexdigest() + ".pdf": url
                       for url in doc_by_url}
        downloaded_urls = {hash_to_url[name] for name in cache_files
                           if name in hash_to_url}
        downloaded_pending = len(downloaded_urls - set(state))

        return {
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
