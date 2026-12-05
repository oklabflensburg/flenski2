#!/usr/bin/env python3
"""
Ingest pipeline: data/documents.json -> Qdrant hybrid collection.

For every unique PDF document in the documents export:
  1. Download the PDF (cache under data/pdf_cache/, skip when cached).
  2. Extract the text with PyMuPDF (local).
  3. Split the text into overlapping chunks.
  4. Compute sparse vectors locally (fastembed, model Qdrant/bm25 —
     term frequencies; Qdrant computes the IDF part via modifier "idf").
  5. Compute dense vectors with the Mistral API (mistral-embed).
  6. Upsert one point per chunk with a stable uuid5 ID.

Incremental: data/ingest_state.json tracks ingested URLs. Documents
already in the state file are skipped. Points of documents that are no
longer present in documents.json are deleted.

Usage (container):
  docker compose run --rm scraper scripts/ingest.py [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--all] [--dry-run] [--rebuild]

Time period: only documents with at least one meeting date inside
[start, end] are ingested. Defaults to the last 7 days up to today.
--all disables the time filter (all documents in the export).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
import uuid

import pymupdf
from fastembed import SparseTextEmbedding
from mistralai.client import Mistral

DOCUMENTS_PATH_DEFAULT = "data/documents.json"
PDF_CACHE_DIR = "data/pdf_cache"
STATE_PATH = "data/ingest_state.json"
FASTEMBED_CACHE_DIR = "data/.cache/fastembed"

USER_AGENT = "FlensburgRatsinfoScraper/1.0 (+local analysis)"
DENSE_BATCH_SIZE = 32          # texts per Mistral embeddings request
UPSERT_BATCH_SIZE = 64         # points per Qdrant upsert request
DENSE_MAX_RETRIES = 5


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def qdrant_request(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    """Send a request to the Qdrant REST API, return (status code, JSON body)."""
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
            return err.code, json.loads(err.read())
        except json.JSONDecodeError:
            return err.code, {}


def download_pdf(url: str, cache_path: str) -> bool:
    """Download the PDF to cache_path. Return True on success."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
    except Exception as err:  # network, HTTP, content errors
        print(f"    Error: download failed: {err}", file=sys.stderr)
        return False
    with open(cache_path, "wb") as fh:
        fh.write(data)
    return True


def extract_text(pdf_path: str) -> str:
    """Extract the text of all pages with PyMuPDF and join hyphenated
    line breaks (German compounds are often split across PDF lines,
    e.g. 'Rats-\\nversammlung' -> 'Ratsversammlung')."""
    try:
        with pymupdf.open(pdf_path) as doc:
            text = "\n\n".join(page.get_text() for page in doc).strip()
    except Exception as err:
        print(f"    Error: extraction failed: {err}", file=sys.stderr)
        return ""
    return re.sub(r"(?<=[a-zA-ZäöüÄÖÜß])-\n(?=[a-zäöüß])\s*", "", text)


def chunk_text(text: str, size: int, overlap: int) -> list[str]:
    """Split text into chunks of about `size` characters with `overlap` overlap.

    Chunks are filled word by word, so they never start or end in the middle
    of a word. The overlap carries whole words from the previous chunk."""
    if not text:
        return []
    words = re.findall(r"\S+\s*", text)
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for word in words:
        current.append(word)
        current_len += len(word)
        if current_len >= size:
            chunks.append("".join(current).strip())
            # Keep whole words worth ~overlap characters as the start of the next chunk
            kept: list[str] = []
            total = 0
            for kept_word in reversed(current):
                if total + len(kept_word) > overlap:
                    break
                kept.insert(0, kept_word)
                total += len(kept_word)
            current = kept
            current_len = total
    tail = "".join(current).strip()
    if tail and (not chunks or len(tail) > overlap):
        chunks.append(tail)
    return chunks


def dense_embed(client: Mistral, model: str, texts: list[str]) -> list[list[float]]:
    """Embed texts with the Mistral API (batched, retry on rate limit)."""
    embeddings: list[list[float]] = []
    for start in range(0, len(texts), DENSE_BATCH_SIZE):
        batch = texts[start:start + DENSE_BATCH_SIZE]
        for attempt in range(DENSE_MAX_RETRIES):
            try:
                response = client.embeddings.create(model=model, inputs=batch)
                break
            except Exception as err:
                if attempt == DENSE_MAX_RETRIES - 1:
                    raise
                wait = 2 ** attempt
                print(f"    Rate limit/error, retry in {wait}s: {err}", file=sys.stderr)
                time.sleep(wait)
        embeddings.extend(item.embedding for item in response.data)
    return embeddings


def upsert_points(base_url: str, points: list[dict]) -> bool:
    """Upsert points into the collection in batches."""
    for start in range(0, len(points), UPSERT_BATCH_SIZE):
        batch = points[start:start + UPSERT_BATCH_SIZE]
        status, body = qdrant_request("PUT", f"{base_url}/points?wait=true", {"points": batch})
        if status not in (200, 201):
            print(f"    Error: upsert failed: HTTP {status} {body}", file=sys.stderr)
            return False
    return True


def delete_points_by_url(base_url: str, url: str) -> bool:
    """Delete all points of one document by its payload document_url."""
    status, body = qdrant_request(
        "POST", f"{base_url}/points/delete?wait=true",
        {"filter": {"must": [{"key": "document_url", "match": {"value": url}}]}},
    )
    if status not in (200, 201):
        print(f"    Error: delete failed for {url}: HTTP {status} {body}", file=sys.stderr)
        return False
    return True


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: str, data) -> None:
    out_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest documents.json into the Qdrant hybrid collection")
    today = dt.date.today()
    parser.add_argument("--start", help="start date YYYY-MM-DD (default: 7 days before --end)")
    parser.add_argument("--end", help="end date YYYY-MM-DD (default: today)")
    parser.add_argument("--all", action="store_true",
                        help="ignore the time period, ingest all documents in the export")
    parser.add_argument("--documents", default=DOCUMENTS_PATH_DEFAULT,
                        help="path to the documents export (JSON)")
    parser.add_argument("--dry-run", action="store_true",
                        help="download, extract and chunk only; print counts; no vectors, no upserts")
    parser.add_argument("--rebuild", action="store_true",
                        help="reprocess all documents, even already ingested ones")
    args = parser.parse_args()

    if args.all:
        period = None
    else:
        end_date = dt.date.fromisoformat(args.end) if args.end else today
        start_date = dt.date.fromisoformat(args.start) if args.start else end_date - dt.timedelta(days=6)
        if start_date > end_date:
            print("Error: --start is after --end.", file=sys.stderr)
            sys.exit(1)
        period = (start_date.isoformat(), end_date.isoformat())

    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    collection = os.environ.get("QDRANT_COLLECTION", "documents")
    mistral_model = os.environ.get("MISTRAL_EMBED_MODEL", "mistral-embed")
    api_key = os.environ.get("MISTRAL_API_KEY", "")
    chunk_size = int(os.environ.get("CHUNK_SIZE", "1000"))
    chunk_overlap = int(os.environ.get("CHUNK_OVERLAP", "150"))
    base = f"{qdrant_url}/collections/{collection}"

    if not args.dry_run and not api_key:
        print("Error: MISTRAL_API_KEY is not set.", file=sys.stderr)
        sys.exit(1)

    # Check that the collection exists
    status, _ = qdrant_request("GET", base)
    if status != 200:
        print(f"Error: collection '{collection}' is missing. Run 'make collection' first.",
              file=sys.stderr)
        sys.exit(1)

    # Load the documents export and the ingest state
    all_documents = load_json(args.documents, {}).get("documents", [])
    state: dict = load_json(STATE_PATH, {})
    current_urls = {doc["url"] for doc in all_documents}

    # Time period filter (default: last 7 days up to today)
    if period is None:
        documents = all_documents
        print(f"{len(documents)} document(s) in the export (no time filter)")
    else:
        documents = [doc for doc in all_documents if in_period(doc, *period)]
        print(f"Time period {period[0]} to {period[1]}: "
              f"{len(documents)} of {len(all_documents)} document(s)", file=sys.stderr)

    # Delete points of documents that disappeared from the export.
    # Skipped while a time filter is active: documents outside the period
    # are not "stale", they are simply outside the window.
    if period is None:
        stale = [url for url in state if url not in current_urls]
        if stale:
            print(f"Deleting {len(stale)} stale document(s) …", file=sys.stderr)
            for url in stale:
                if delete_points_by_url(base, url):
                    del state[url]
            save_json(STATE_PATH, state)

    skipped = processed = failed = 0
    total_chunks = 0

    # Vector models
    dense_client = Mistral(api_key=api_key) if not args.dry_run else None
    bm25 = None
    if not args.dry_run:
        bm25 = SparseTextEmbedding(
            model_name="Qdrant/bm25",
            language=os.environ.get("BM25_LANGUAGE", "german"),
            cache_dir=FASTEMBED_CACHE_DIR,
        )

    os.makedirs(PDF_CACHE_DIR, exist_ok=True)

    for idx, doc in enumerate(documents, start=1):
        url = doc["url"]
        title = doc.get("title", "")
        prefix = f"[{idx}/{len(documents)}]"

        if url in state and not args.rebuild:
            skipped += 1
            continue

        print(f"{prefix} {title}", file=sys.stderr)

        if args.rebuild and url in state:
            # Remove the old points first: the new run may produce fewer chunks
            delete_points_by_url(base, url)

        # 1. Download (cached)
        cache_name = hashlib.sha1(url.encode()).hexdigest() + ".pdf"
        cache_path = os.path.join(PDF_CACHE_DIR, cache_name)
        if not os.path.exists(cache_path):
            if not download_pdf(url, cache_path):
                failed += 1
                continue  # not recorded in state: retried on the next run

        # 2. Extract
        text = extract_text(cache_path)
        if not text:
            print("    Warning: no extractable text (scanned PDF?), skipped.", file=sys.stderr)
            state[url] = {"chunks": 0, "ingested_at": now_iso(), "note": "no text"}
            failed += 1
            continue

        # 3. Chunk
        chunks = chunk_text(text, chunk_size, chunk_overlap)
        total_chunks += len(chunks)
        print(f"    {len(chunks)} chunks ({len(text)} characters)", file=sys.stderr)

        if args.dry_run:
            processed += 1
            continue

        # 4. Sparse vectors (BM25 term frequencies)
        sparse_embeddings = list(bm25.embed(chunks))

        # 5. Dense vectors (Mistral API)
        try:
            dense_embeddings = dense_embed(dense_client, mistral_model, chunks)
        except Exception as err:
            print(f"    Error: dense embedding failed: {err}", file=sys.stderr)
            failed += 1
            continue  # not recorded in state: retried on the next run

        # 6. Upsert points
        points = []
        for chunk_index, (chunk, sparse, dense) in enumerate(
                zip(chunks, sparse_embeddings, dense_embeddings)):
            points.append({
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{url}#{chunk_index}")),
                "vector": {
                    "default": dense,
                    "sparse": {"indices": sparse.indices.tolist(),
                               "values": sparse.values.tolist()},
                },
                "payload": {
                    "text": chunk,
                    "chunk_index": chunk_index,
                    "document_url": url,
                    "filename": doc.get("filename"),
                    "title": doc.get("title"),
                    "type": doc.get("type"),
                    "size_hint": doc.get("size_hint"),
                    "found_in": doc.get("found_in", []),
                },
            })
        if not upsert_points(base, points):
            failed += 1
            continue

        state[url] = {"chunks": len(chunks), "ingested_at": now_iso()}
        processed += 1
        save_json(STATE_PATH, state)  # save after each document: resume-safe

    if not args.dry_run:
        save_json(STATE_PATH, state)

    mode = " (dry run)" if args.dry_run else (" (rebuild)" if args.rebuild else "")
    period_note = "" if period is None else f" period={period[0]}..{period[1]}"
    print(f"\nDone{mode}{period_note}: processed={processed} skipped={skipped} failed={failed} "
          f"chunks={total_chunks}", file=sys.stderr)


def in_period(doc: dict, start: str, end: str) -> bool:
    """True if any meeting date of the document is inside [start, end]."""
    for ctx in doc.get("found_in", []):
        date = ctx.get("meeting_date")
        if date and start <= date <= end:
            return True
    return False


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


if __name__ == "__main__":
    main()
