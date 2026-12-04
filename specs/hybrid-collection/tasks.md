# Tasks: hybrid document collection

Order: implement top to bottom. Each task states result, affected files, and
verification. Requirements refer to specs/hybrid-collection/spec.md.

## T1 — Hybrid collection config (R5)

- Result: `scripts/create_collection.py` creates named dense vector `default` and
  sparse vector `sparse` (BM25). Schema-derived payload indexes unchanged.
- Files: `scripts/create_collection.py`.
- Verify: `make collection`; `curl -s localhost:6333/collections/documents | jq
  '.result.config.params'` shows `vectors` and `sparse_vectors`.

## T2 — Dependencies and configuration (R3, R4, R8)

- Result: `requirements.txt` (scraper image) and `api/requirements.txt` include
  `pymupdf`, `fastembed`, `mistral`. `.env.example` lists `MISTRAL_API_KEY`,
  `MISTRAL_EMBED_MODEL`, `CHUNK_SIZE`, `CHUNK_OVERLAP`. Compose passes the key to
  scraper and api; api mounts `./data:ro`.
- Files: `requirements.txt`, `api/requirements.txt`, `.env.example`,
  `docker-compose.yml`.
- Verify: `make build` succeeds; container env contains the key when `.env` is set.

## T3 — Download, extract, chunk (R1, R2)

- Result: `scripts/ingest.py` reads `data/documents.json`, downloads each unique
  PDF to `data/pdf_cache/<sha1(url)>.pdf` (skip when cached), extracts text with
  PyMuPDF, splits into chunks. `--dry-run` prints counts only. Broken PDFs are
  logged and skipped.
- Files: `scripts/ingest.py`.
- Verify: `make ingest ARGS=--dry-run` lists documents and chunk counts.

## T4 — Vectors and upsert (R3, R4, R6)

- Result: chunks get sparse (fastembed BM25, persisted IDF statistics under
  `data/bm25/`) and dense vectors (mistral-embed, batch 32, retry on 429). Points
  with stable uuid5 IDs are upserted with payload per R5.
- Files: `scripts/ingest.py`.
- Verify: `make ingest` (small `--start/--end` window); Qdrant `points_count > 0`;
  sample point has both vectors and full payload.

## T5 — Incremental state and stale cleanup (R6)

- Result: `data/ingest_state.json` tracks ingested URLs. Skipped documents log as
  such. URLs absent from `documents.json` are deleted by payload filter
  `document_url`. `--rebuild` reprocesses all documents.
- Files: `scripts/ingest.py`.
- Verify: second `make ingest` skips all; AC5 manual check.

## T6 — Search endpoint (R7)

- Result: `POST /search` in the API computes dense + sparse query vectors and runs
  the Qdrant hybrid query (RRF). 404 when collection missing, 502 on upstream
  errors. Documented via OpenAPI.
- Files: `api/app.py`.
- Verify: `curl -X POST localhost:8000/search -d '{"query":"Haushalt","limit":5}'`
  returns hits with score, text, metadata.

## T7 — Makefile (R6)

- Result: `make ingest` target (`ARGS` passthrough as for `scrape`), help updated.
- Files: `Makefile`.
- Verify: `make help` lists ingest.

## T8 — Final verification (all AC)

- Result: all acceptance criteria checked and recorded below.
- Verify: run AC1–AC5 commands; record pass/fail.

## Verification record

| AC | Method | Result |
|----|--------|--------|
| AC1 | `make collection`; `GET /collections/documents` | passed — `vectors: {default: 1024, Cosine}`, `sparse_vectors: {sparse: {modifier: idf}}`; `/health` 200 |
| AC2 | `make ingest` (78 docs); scroll sample point | passed — 2290 points; sample has `default` (1024d) + `sparse` vectors and full payload (text, chunk_index, document_url, metadata, found_in) |
| AC3 | second `make ingest` run | passed — processed=0, skipped=78, points unchanged |
| AC4 | `curl -X POST /search {"query":"Haushalt 2026 Kulturbüro","limit":3}` | passed — 3 hits with RRF score, chunk text and meeting metadata (Kulturbüro/Hauptausschuss); empty query returns 422 |
| AC5 | remove last document from documents.json, `make ingest`, restore, `make ingest` | passed — points 2290 → 2287 (stale delete), restored to 2290 (processed=1) |

## Implementation notes

- Qdrant 1.20 requires `match: {"value": ...}` in filters (plain-string match
  is rejected); the ingest stale-delete uses the object form.
- fastembed `Qdrant/bm25` sends term frequencies; Qdrant computes IDF via the
  sparse vector `modifier: "idf"` — no client-side corpus statistics (spec R3
  updated accordingly).
- The Mistral SDK client lives at `mistralai.client` in mistralai 3.x
  (`from mistralai.client import Mistral`).
