#!/usr/bin/env python3
"""
Ingest pipeline: data/documents.json -> Qdrant hybrid collection.

For every unique PDF document in the documents export:
  1. Download the PDF (cache under data/pdf_cache/, skip when cached).
     The cached file is deleted again after the document was successfully
     ingested, so the cache only holds downloads of pending or failed
     documents.
     PDFs larger than LARGE_PDF_MB (default 10 MB) are moved to
     data/pdf_cache/large/ and skipped: huge exports are usually
     spreadsheet dumps that dominate embedding costs and add noise.
  2. Extract the text with PyMuPDF (local).
  3. Split the text into overlapping chunks.
  4. Compute sparse vectors locally (fastembed, model Qdrant/bm25 —
     term frequencies; Qdrant computes the IDF part via modifier "idf").
  5. Compute dense vectors with the Mistral API (mistral-embed).
  6. Upsert one point per chunk with a stable uuid5 ID.

Incremental: data/ingest_state.json tracks ingested URLs. Documents
already in the state file are skipped, so multiple runs with different
documents.json exports (e.g. different date ranges) accumulate in the
collection. The ingest never deletes existing points; only --rebuild
replaces the points of the documents it reprocesses.

Single runner: a lock file (data/ingest.lock) ensures only one ingest
runs at a time; a second concurrent run refuses to start (concurrent
runs corrupt the shared ingest_state.json and PDF cache). This makes
overlapping cron and manual runs safe.

At the end of a run, its token usage (Mistral embeddings) is reported to
the statistics endpoint of the API (POST /stats/track), so the ingest
shows up in the statistics dashboard.

Usage (container):
  docker compose run --rm scraper scripts/ingest.py [--dry-run] [--rebuild]

No time filter: all documents in the export that are not yet in the
ingest state are processed; --rebuild reprocesses all of them.
"""

from __future__ import annotations

import argparse
import atexit
import datetime as dt
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
import uuid

import pymupdf
from fastembed import SparseTextEmbedding
from mistralai.client import Mistral

import runlog   # scripts/runlog.py (the script's directory is on sys.path)

DOCUMENTS_PATH_DEFAULT = "data/documents.json"
PDF_CACHE_DIR = "data/pdf_cache"
PDF_CACHE_LARGE_DIR = os.path.join(PDF_CACHE_DIR, "large")  # oversized PDFs, not ingested
STATE_PATH = "data/ingest_state.json"
LOCK_PATH = "data/ingest.lock"
STALE_LOCK_HOURS = 24      # a lock from a crashed/killed run is replaced after this
FASTEMBED_CACHE_DIR = "data/.cache/fastembed"

USER_AGENT = "FlensburgRatsinfoScraper/1.0 (+local analysis)"
DENSE_BATCH_SIZE = 32          # texts per Mistral embeddings request
UPSERT_BATCH_SIZE = 64         # points per Qdrant upsert request
DENSE_MAX_RETRIES = 5
QDRANT_MAX_RETRIES = 3         # attempts per Qdrant request (network errors, HTTP 5xx)
DOWNLOAD_MAX_RETRIES = 3       # attempts per PDF download


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def qdrant_request(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    """Send a request to the Qdrant REST API, return (status code, JSON body).

    Transient errors (network failures, HTTP 5xx) are retried up to
    QDRANT_MAX_RETRIES times with exponential backoff. Status 0 means
    the Qdrant host could not be reached at all."""
    data = json.dumps(payload).encode() if payload is not None else None
    attempt = 0
    while True:
        attempt += 1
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
            if err.code < 500 or attempt >= QDRANT_MAX_RETRIES:
                return err.code, body
            detail = f"HTTP {err.code} {body}"
        except OSError as err:  # URLError: DNS failure, refused connection, timeout
            if attempt >= QDRANT_MAX_RETRIES:
                return 0, {"error": str(err)}
            detail = str(err)
        wait = 2 ** (attempt - 1)
        print(f"    Qdrant request failed: {detail}. "
              f"Retry {attempt}/{QDRANT_MAX_RETRIES} in {wait}s …", file=sys.stderr)
        time.sleep(wait)


def download_pdf(url: str, cache_path: str) -> bool:
    """Download the PDF to cache_path. Return True on success.

    Transient errors (network failures, HTTP 5xx) are retried up to
    DOWNLOAD_MAX_RETRIES times with exponential backoff; permanent HTTP
    errors (4xx) fail immediately."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, DOWNLOAD_MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            break
        except urllib.error.HTTPError as err:
            if err.code < 500 or attempt >= DOWNLOAD_MAX_RETRIES:
                print(f"    Error: download failed: HTTP {err.code}", file=sys.stderr)
                return False
            detail = f"HTTP {err.code}"
        except Exception as err:  # network, content errors
            if attempt >= DOWNLOAD_MAX_RETRIES:
                print(f"    Error: download failed after "
                      f"{DOWNLOAD_MAX_RETRIES} attempts: {err}", file=sys.stderr)
                return False
            detail = str(err)
        wait = 2 ** (attempt - 1)
        print(f"    Download failed: {detail}. "
              f"Retry {attempt}/{DOWNLOAD_MAX_RETRIES} in {wait}s …", file=sys.stderr)
        time.sleep(wait)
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


def dense_embed(client: Mistral, model: str, texts: list[str],
                usage: dict[str, int] | None = None) -> list[list[float]]:
    """Embed texts with the Mistral API (batched, retried with backoff).
    When `usage` is given, the prompt token counts of the responses are
    accumulated into it (for the statistics report)."""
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
                # The SDK exposes the HTTP status as `status_code`; only
                # 429 is actually a rate limit, everything else (DNS, 5xx)
                # should be labeled for what it is.
                kind = ("Rate limit" if getattr(err, "status_code", None) == 429
                        else "Embedding request failed")
                wait = 2 ** attempt
                print(f"    {kind}, retry in {wait}s: {err}", file=sys.stderr)
                time.sleep(wait)
        if usage is not None:
            tokens = getattr(response, "usage", None)
            if tokens is not None:
                usage["prompt"] += getattr(tokens, "prompt_tokens", 0) or 0
        embeddings.extend(item.embedding for item in response.data)
    return embeddings


def report_ingest_stats(processed: int, failed: int, chunks: int,
                        tokens_prompt: int, duration_ms: int, rebuild: bool) -> None:
    """Report the finished run to the statistics endpoint of the API
    (best effort: a failure here never fails the ingest)."""
    api_url = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")
    description = f"{processed} Dokumente, {chunks} Chunks"
    if failed:
        description += f", {failed} Fehler"
    if rebuild:
        description += " (Rebuild)"
    payload = {
        "kind": "ingest",
        "status": 200,
        "duration_ms": duration_ms,
        "results": processed,
        "tokens_prompt": tokens_prompt,
        "query": description,
    }
    req = urllib.request.Request(api_url + "/stats/track",
                                 data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        print(f"Run reported to the statistics ({tokens_prompt} embedding tokens).",
              file=sys.stderr)
    except OSError as err:
        print(f"Note: could not report the run to the statistics: {err}",
              file=sys.stderr)


def upsert_points(base_url: str, points: list[dict]) -> bool:
    """Upsert points into the collection in batches."""
    for start in range(0, len(points), UPSERT_BATCH_SIZE):
        batch = points[start:start + UPSERT_BATCH_SIZE]
        status, body = qdrant_request("PUT", f"{base_url}/points?wait=true", {"points": batch})
        if status not in (200, 201):
            detail = f"HTTP {status} {body}" if status else body.get("error", body)
            print(f"    Error: upsert failed: {detail}", file=sys.stderr)
            return False
    return True


def delete_points_by_url(base_url: str, url: str) -> bool:
    """Delete all points of one document by its payload document_url."""
    status, body = qdrant_request(
        "POST", f"{base_url}/points/delete?wait=true",
        {"filter": {"must": [{"key": "document_url", "match": {"value": url}}]}},
    )
    if status not in (200, 201):
        detail = f"HTTP {status} {body}" if status else body.get("error", body)
        print(f"    Error: delete failed for {url}: {detail}", file=sys.stderr)
        return False
    return True


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as err:
        print(f"Warning: {path} is corrupt ({err}); treating as empty. "
              "Documents will be re-ingested.", file=sys.stderr)
        return default


def save_json(path: str, data) -> None:
    out_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    # Atomic write: a crash can no longer leave a truncated (empty) file behind
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def acquire_lock() -> bool:
    """Try to become the only running ingest.

    Creates data/ingest.lock exclusively. While the lock exists, another
    ingest refuses to start (it prints who holds the lock). A lock older
    than STALE_LOCK_HOURS counts as stale (run was killed or crashed)
    and is replaced with a warning. The lock is released on exit; a hard
    kill (SIGKILL, host crash) leaves it behind for the stale check.
    """
    def create() -> bool:
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"started {now_iso()} pid {os.getpid()}\n")
        return True

    if create():
        return True
    age_hours = (time.time() - os.stat(LOCK_PATH).st_mtime) / 3600
    if age_hours < STALE_LOCK_HOURS:
        with open(LOCK_PATH, encoding="utf-8") as fh:
            holder = fh.read().strip()
        print(f"Error: another ingest is already running "
              f"({holder or LOCK_PATH}); not starting.", file=sys.stderr)
        print("If this is wrong, remove the lock file: " + LOCK_PATH,
              file=sys.stderr)
        return False
    print(f"Warning: replacing stale lock {LOCK_PATH} "
          f"(age {age_hours:.1f} h).", file=sys.stderr)
    try:
        os.remove(LOCK_PATH)
    except OSError as err:
        print(f"Error: cannot remove stale lock: {err}", file=sys.stderr)
        return False
    return create()


def release_lock() -> None:
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------
def main() -> None:
    runlog.setup("ingest")   # mirror all output into log/ingest_<timestamp>.log
    start = time.perf_counter()
    usage = {"prompt": 0}   # Mistral embedding tokens, for the statistics
    parser = argparse.ArgumentParser(
        description="Ingest documents.json into the Qdrant hybrid collection")
    parser.add_argument("--documents", default=DOCUMENTS_PATH_DEFAULT,
                        help="path to the documents export (JSON)")
    parser.add_argument("--dry-run", action="store_true",
                        help="download, extract and chunk only; print counts; no vectors, no upserts")
    parser.add_argument("--rebuild", action="store_true",
                        help="reprocess all documents, even already ingested ones")
    args = parser.parse_args()

    # Single runner: refuse to start while another ingest is running
    # (cron or manual). The lock is released on exit; SIGTERM (docker
    # stop) also exits cleanly so a stopped run leaves no lock behind.
    if not acquire_lock():
        sys.exit(1)
    atexit.register(release_lock)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    collection = os.environ.get("QDRANT_COLLECTION", "documents")
    mistral_model = os.environ.get("MISTRAL_EMBED_MODEL", "mistral-embed")
    api_key = os.environ.get("MISTRAL_API_KEY", "")
    chunk_size = int(os.environ.get("CHUNK_SIZE", "1000"))
    chunk_overlap = int(os.environ.get("CHUNK_OVERLAP", "150"))
    large_pdf_mb = float(os.environ.get("LARGE_PDF_MB", "10"))
    large_pdf_bytes = large_pdf_mb * 1024 * 1024
    base = f"{qdrant_url}/collections/{collection}"

    if not args.dry_run and not api_key:
        print("Error: MISTRAL_API_KEY is not set.", file=sys.stderr)
        sys.exit(1)

    # Check that the collection exists
    status, body = qdrant_request("GET", base)
    if status == 0:
        print(f"Error: cannot reach Qdrant at {qdrant_url}: "
              f"{body.get('error', body)}", file=sys.stderr)
        sys.exit(1)
    if status != 200:
        print(f"Error: collection '{collection}' is missing. Run 'make collection' first.",
              file=sys.stderr)
        sys.exit(1)

    # Load the documents export and the ingest state. The export is not the
    # source of truth for the collection: documents from earlier runs
    # (other date ranges, recherche exports) stay indexed, so runs add up.
    all_documents = load_json(args.documents, {}).get("documents", [])
    state: dict = load_json(STATE_PATH, {})

    # All documents in the export; already-ingested ones are skipped below
    documents = all_documents
    print(f"{len(documents)} document(s) in the export")

    skipped = processed = failed = too_large = 0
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
    os.makedirs(PDF_CACHE_LARGE_DIR, exist_ok=True)

    for idx, doc in enumerate(documents, start=1):
        url = doc["url"]
        title = doc.get("title", "")
        prefix = f"[{idx}/{len(documents)}]"

        if url in state and not args.rebuild:
            skipped += 1
            continue

        print(f"{prefix} {title}", file=sys.stderr)

        try:
            if args.rebuild and url in state:
                # Remove the old points first: the new run may produce fewer chunks
                delete_points_by_url(base, url)

            # 1. Download (cached). Oversized PDFs go to a separate folder
            #    and are skipped (recorded in state with note "too large").
            cache_name = hashlib.sha1(url.encode()).hexdigest() + ".pdf"
            cache_path = os.path.join(PDF_CACHE_DIR, cache_name)
            large_path = os.path.join(PDF_CACHE_LARGE_DIR, cache_name)
            if not os.path.exists(cache_path) and not os.path.exists(large_path):
                if not download_pdf(url, cache_path):
                    failed += 1
                    continue  # not recorded in state: retried on the next run
            if os.path.exists(cache_path) and os.path.getsize(cache_path) > large_pdf_bytes:
                os.replace(cache_path, large_path)
            if os.path.exists(large_path):
                size_mb = os.path.getsize(large_path) / (1024 * 1024)
                print(f"    Skipping: {size_mb:.1f} MB > {large_pdf_mb:g} MB limit "
                      f"(cached under {PDF_CACHE_LARGE_DIR}/)", file=sys.stderr)
                state[url] = {"chunks": 0, "ingested_at": now_iso(), "note": "too large"}
                too_large += 1
                save_json(STATE_PATH, state)
                continue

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
                dense_embeddings = dense_embed(dense_client, mistral_model, chunks,
                                                usage)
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
                print(f"    Document not ingested: "
                      f"{json.dumps(doc, ensure_ascii=False)}", file=sys.stderr)
                failed += 1
                continue  # not recorded in state: retried on the next run

            state[url] = {"chunks": len(chunks), "ingested_at": now_iso()}
            processed += 1
            save_json(STATE_PATH, state)  # save after each document: resume-safe
            # The PDF is not needed anymore (a rebuild re-downloads it)
            try:
                os.remove(cache_path)
            except OSError:
                pass
        except Exception as err:
            print(f"    Error: {type(err).__name__}: {err}", file=sys.stderr)
            print(f"    Document: {json.dumps(doc, ensure_ascii=False)}", file=sys.stderr)
            failed += 1
            continue  # not recorded in state: retried on the next run

    if not args.dry_run:
        save_json(STATE_PATH, state)

    mode = " (dry run)" if args.dry_run else (" (rebuild)" if args.rebuild else "")
    print(f"\nDone{mode}: processed={processed} skipped={skipped} "
          f"large={too_large} failed={failed} chunks={total_chunks}", file=sys.stderr)

    # Report the run (and its token usage) to the statistics dashboard
    if not args.dry_run and (processed or usage["prompt"]):
        report_ingest_stats(processed, failed, total_chunks, usage["prompt"],
                             round((time.perf_counter() - start) * 1000),
                             args.rebuild)

    # Rebuild the index statistics cache from the collection so the
    # dashboard reflects everything indexed (documents from earlier
    # exports included). Best effort: a failure here never fails the
    # ingest; the next run rebuilds the cache again.
    if not args.dry_run and processed:
        rebuild = subprocess.run(
            [sys.executable, "scripts/build_index_stats.py"], check=False)
        if rebuild.returncode != 0:
            print("Warning: could not rebuild the index statistics cache.",
                  file=sys.stderr)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


if __name__ == "__main__":
    main()
