#!/usr/bin/env python3
"""
Index statistics cache: Qdrant collection -> data/index_stats.json.

The statistics dashboard (GET /stats) reports which documents, meeting
dates, committees and document types are indexed. Since ingests
accumulate across documents.json exports (multiple scrape runs with
different date ranges), the current export is no longer the source of
truth for the index - the collection is. This script scrolls the
collection and aggregates the payload into the same "index" structure
the dashboard expects, so documents from earlier exports are counted.

The ingest rebuilds the cache automatically at the end of every run;
run it manually after `make collection` + `make ingest` or to repair a
lost/corrupt cache file:

  docker compose run --rm scraper scripts/build_index_stats.py

Output (atomic write): data/index_stats.json, read by the API.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from collections import Counter

CACHE_PATH = "data/index_stats.json"
STATE_PATH = "data/ingest_state.json"
SCROLL_PAGE_SIZE = 512


def qdrant_request(method: str, url: str, payload: dict | None = None
                   ) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read()
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read())
        except json.JSONDecodeError:
            body = {}
        return err.code, body
    except OSError as err:
        return 0, {"error": str(err)}


def aggregate(base_url: str) -> dict:
    """Scroll the whole collection and aggregate the payload by document."""
    by_type: Counter = Counter()
    by_committee: Counter = Counter()
    by_month: Counter = Counter()
    meetings: set[str] = set()
    dates: list[str] = []
    documents = 0
    chunks = 0
    seen: set[str] = set()

    token = None
    while True:
        status, body = qdrant_request("POST", f"{base_url}/points/scroll", {
            "limit": SCROLL_PAGE_SIZE,
            **({"offset": token} if token else {}),
            "with_payload": {"include": ["document_url", "type", "found_in"]},
            "with_vector": False,
        })
        if status != 200:
            detail = f"HTTP {status} {body}" if status else body.get("error", body)
            raise RuntimeError(f"scroll failed: {detail}")
        result = body.get("result", {})
        for point in result.get("points", []):
            chunks += 1
            payload = point.get("payload", {})
            url = payload.get("document_url")
            if not url or url in seen:
                continue
            # Payload metadata repeats on every chunk of a document;
            # count it once per document.
            seen.add(url)
            documents += 1
            if payload.get("type"):
                by_type[payload["type"]] += 1
            doc_dates = [ctx.get("meeting_date") for ctx in payload.get("found_in", [])
                         if ctx.get("meeting_date")]
            if doc_dates:
                first = min(doc_dates)
                dates.append(first)
                by_month[first[:7]] += 1
            for ctx in payload.get("found_in", []):
                if ctx.get("committee"):
                    by_committee[ctx["committee"]] += 1
                if ctx.get("meeting_title"):
                    meetings.add(ctx["meeting_title"])
        token = result.get("next_page_token")
        if not token:
            break

    return {
        "documents": documents,
        "chunks": chunks,
        "meetings": len(meetings),
        "period": ({"from": min(dates), "to": max(dates)} if dates else None),
        "by_month": [{"month": month, "documents": count}
                     for month, count in sorted(by_month.items())],
        "by_type": dict(by_type.most_common()),
        "by_committee": dict(by_committee.most_common()),
    }


def main() -> None:
    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    collection = os.environ.get("QDRANT_COLLECTION", "documents")
    base = f"{qdrant_url}/collections/{collection}"

    status, _ = qdrant_request("GET", base)
    if status == 0:
        print("Error: cannot reach Qdrant.", file=sys.stderr)
        sys.exit(1)
    if status != 200:
        print(f"Error: collection '{collection}' is missing.", file=sys.stderr)
        sys.exit(1)

    index = aggregate(base)

    # The last ingest timestamp still comes from the ingest state
    last_ingest = None
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            timestamps = [entry.get("ingested_at") for entry in json.load(fh).values()
                          if entry.get("ingested_at")]
        last_ingest = max(timestamps) if timestamps else None
    except (OSError, json.JSONDecodeError):
        pass
    index["last_ingest"] = last_ingest

    cache = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "index": index,
    }
    tmp_path = CACHE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, CACHE_PATH)

    print(f"Index statistics cache written to {CACHE_PATH}: "
          f"{index['documents']} documents, {index['chunks']} chunks, "
          f"period {index['period']}")


if __name__ == "__main__":
    main()
