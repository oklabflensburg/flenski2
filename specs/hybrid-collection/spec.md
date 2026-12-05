# Hybrid document collection (PDF ingest + hybrid search)

## Problem

`data/documents.json` holds PDF URLs and metadata. The PDF content is not searchable.
Goal: store extracted PDF text with the scraped metadata in a Qdrant hybrid collection
(dense + sparse vectors), and expose hybrid search through the API.

## Requirements

- **R1 PDF download and text extraction.** Download each unique PDF from
  `documents[].url`. Cache files under `data/pdf_cache/`. Extract text with a local
  Python library (PyMuPDF); hyphenated line breaks are joined (German compounds
  split across PDF lines, e.g. "Rats-\nversammlung"). Documents that fail to
  download or parse are logged and skipped. No OCR.
- **R2 Chunking.** Split each document text into overlapping chunks. Default: 1000
  characters, 150 overlap. Configurable by env (`CHUNK_SIZE`, `CHUNK_OVERLAP`).
  Chunks are filled word by word and never start or end in the middle of a word;
  the overlap carries whole words. Each chunk becomes one Qdrant point.
- **R3 Sparse vectors.** Compute sparse vectors locally with fastembed, model
  `Qdrant/bm25` (term-frequency values). The corpus language (env
  `BM25_LANGUAGE`, default `german`) selects the BM25 stopwords and stemmer.
  Qdrant computes the IDF part server-side through the sparse vector config
  `modifier: "idf"`. No client-side corpus statistics; incremental ingest stays
  consistent automatically. Changing the language requires a full
  re-ingest (`make ingest ARGS="--rebuild"`).
- **R4 Dense vectors.** Compute dense vectors with the Mistral API (`mistral-embed`,
  dimension from `QDRANT_VECTOR_SIZE`, default 1024). API key from env
  `MISTRAL_API_KEY`. Send chunks in batches (default 32). Retry with backoff on
  HTTP 429.
- **R5 Hybrid collection.** Collection `documents` (env `QDRANT_COLLECTION`) holds
  named vector `default` (dense, `QDRANT_VECTOR_SIZE`/`QDRANT_DISTANCE`) and sparse
  vector `sparse` with `modifier: "idf"` (BM25). Payload per point: `text`,
  `chunk_index`, `document_url`, `filename`, `title`, `type`, `size_hint`,
  `found_in` (meeting contexts). Payload indexes stay derived from
  `data/documents.schema.json` plus `document_url` and `chunk_index`;
  `make collection` keeps its recreate-with-warning behavior.
- **R6 Ingest pipeline.** New script `scripts/ingest.py`, run in the scraper
  container via `make ingest`. Reads `data/documents.json`. Incremental by document
  URL: state file `data/ingest_state.json` lists ingested URLs; already ingested
  documents are skipped. Point IDs are `uuid5(url + "#" + chunk_index)` so re-upserts
  are stable. Points of documents no longer present in `documents.json` are deleted
  on the next run.
- **R7 Search endpoint.** `POST /search` in the API with body
  `{"query": "...", "limit": 10, "mode": "hybrid|lexical|semantic",
  "filters": {...}, "recency_boost": 0.0..1.0}`. Modes: hybrid (dense + sparse
  prefetch, RRF fusion), lexical (sparse/BM25 only), semantic (dense only).
  Filter fields `committee` and `type` accept one value or a list (values
  within one field are OR-combined); `date_from`/`date_to` restrict the meeting
  date. Committee and date filters use Qdrant `nested` conditions on the
  `found_in` array (dot notation does not match through arrays of objects).
  `recency_boost > 0` fetches 5x candidates and re-ranks them in the API:
  each hit's score is multiplied by `(1 + boost * 2^(-age_days/90))` based on
  the newest meeting date in `found_in` (90-day half-life); hits carry the
  original `base_score`. Returns 404 when the collection is missing. Errors
  from Mistral/Qdrant return 502. CORS is open so the web frontend can call
  the API.
- **R9 Web frontend.** Static HTML/CSS/JS under `web/`, served by an nginx
  container (`make up`, port `WEB_PORT`, default 8081). German UI: search box,
  mode switch (hybrid/lexical/semantic), limit, multi-select filters
  (committee checkbox list with text filter, type chips, meeting date range),
  recency-boost toggle with strength slider, result cards with (boosted) score,
  metadata badges and expandable chunk text; document titles link to the
  source PDF. After each search, a status line summarizes the effective query
  (query text, mode, filters, recency boost, hit count).
- **R10 MCP server.** An MCP server under `mcp/` (official Python SDK,
  pinned `mcp<2`) exposes the query API as tools for other apps: `search`
  (query, mode, filters, recency boost; delegates to `POST /search`) and
  `health`. Two transports: stdio (compose service `mcp`, profile `mcp`,
  spawned per client connection via `docker compose run --rm -T mcp`) and
  streamable HTTP (compose service `mcp-http`, port `MCP_HTTP_PORT`, starts
  with `make up`, endpoint `/mcp`). HTTP mode validates the Host header
  (DNS rebinding protection; allowlist via `MCP_ALLOWED_HOSTS`,
  127.0.0.1/localhost by default). Talks to the API via `API_INTERNAL_URL`.
  `make mcp-test` runs a stdio client that lists the tools and performs a
  health check and a search; `make mcp` prints the registration snippets
  for MCP clients.
- **R11 Flenski chat assistant.** AI chat website ("Flenski", German UI) that
  informs citizens about Flensburg city politics. Service under `chat/`
  (port `CHAT_PORT`, default 8082): FastAPI backend that is an MCP *client* —
  it spawns the R10 MCP server per request (stdio) and exposes the `search`
  tool to the Mistral chat model (`CHAT_MODEL`) via function calling
  (up to 4 tool rounds). The system prompt includes today's date
  (Europe/Berlin, computed per request) with rules to resolve relative
  time expressions ('dieses Jahr', 'letzter Monat', 'aktuell') into
  concrete date_from/date_to filters. German system prompt: research first,
  answer only from tool results, cite sources, plain language. The static chat UI is
  served from the same service (stateless backend, conversation state in the
  browser; answers render with deduplicated source links to the PDFs).
  Transparency: every tool call is returned to the UI (`searches` array
  with query, mode, filters, recency boost and hit count) and shown as a
  collapsible "Recherche" block per answer. `make up` starts it.
- **R8 Configuration.** New env vars in `.env.example`: `MISTRAL_API_KEY` (empty
  placeholder), `MISTRAL_EMBED_MODEL`, `BM25_LANGUAGE`, `CHUNK_SIZE`,
  `CHUNK_OVERLAP`. Compose passes them to the scraper and api services.

## Acceptance criteria

- **AC1** (R5): After `make collection`, `GET /collections/documents` shows the dense
  vector config and the sparse BM25 vector. `GET /health` stays 200.
- **AC2** (R1–R6): After `make ingest`, `points_count > 0`. A sample point has both
  vector types and a complete payload (`text`, `chunk_index`, document metadata,
  `found_in`).
- **AC3** (R6): A second `make ingest` run skips all ingested documents and changes
  no points (state file hit).
- **AC4** (R7): `POST /search` with a German query returns hits, each with score,
  chunk text and metadata (hybrid RRF fusion active).
- **AC5** (R6): Remove one document from `documents.json`, run `make ingest`: its
  points are gone.

## Out of scope

- OCR for scanned PDFs (log and skip).
- Embedding via a local model (Mistral API only).
- Collection management endpoints (list, delete) beyond `make collection`.

## Assumptions

- All PDFs are public; downloading them is permitted (same source the scraper reads).
- `mistral-embed` is the dense model (1024 dimensions).
- The same PDF in several meetings yields one set of points; `found_in` carries all
  meeting contexts.
- The user provides a valid `MISTRAL_API_KEY` in `.env`.
