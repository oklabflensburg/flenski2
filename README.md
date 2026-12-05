# Flenski – Ratsinformationssystem Flensburg

Pipeline and services around the council information system of the city of
Flensburg ([ratsinfo.flensburg.de](https://ratsinfo.flensburg.de/termine)):
the public council documents (resolution drafts, minutes, session packages …)
are scraped, indexed in a hybrid vector database and made searchable – for
humans via a search UI and an AI chat assistant, and for other apps via a
REST API and an MCP server.

```
Scrape (SD.NET RIM) ──▶ data/documents.json ──▶ Ingest (chunk, embed) ──▶ Qdrant
                                                                 (hybrid: dense + sparse)
                                                                          │
                            ┌─────────────────────────────────────────────┤
                            ▼                        ▼                    ▼
                    API (FastAPI)            Web search UI        Flenski chat
                    POST /search             (deutsch)           (AI assistant, MCP client)
                            ▲                                             │
                            └────────────── MCP server (stdio) ─────────┘
                                             search + health tools
```

## Services

| Service   | URL                                    | Purpose                                           |
|-----------|----------------------------------------|---------------------------------------------------|
| Qdrant    | http://localhost:6333 (REST, dashboard) | Vector database, hybrid collection `documents`    |
| API       | http://localhost:8000 (docs: `/docs`)  | Search API (`POST /search`), health check        |
| Web       | http://localhost:8081                  | Search UI with filters, modes, recency boost      |
| Flenski   | http://localhost:8082                  | German AI chat assistant for citizens            |
| Scraper   | – (run on demand)                      | Scrapes meetings and PDFs into `data/`            |
| MCP       | – (spawned per client connection)      | MCP tools `search` and `health`                   |

## Prerequisites

- Docker (with compose plugin)
- `make`
- A Mistral API key (for embeddings and the chat model)

## Setup

```bash
cp .env.example .env
# edit .env and set MISTRAL_API_KEY (required for ingest, search and Flenski)
```

## Quickstart

```bash
make up          # start Qdrant, API, search UI and Flenski
make scrape      # scrape the current month into data/documents.json
make collection  # (re)create the Qdrant collection from the schema
make ingest      # download PDFs, extract, chunk, embed, upsert
```

Then:

- Search UI: http://localhost:8081
- Chat with Flenski: http://localhost:8082
- API docs: http://localhost:8000/docs
- Qdrant dashboard: http://localhost:6333/dashboard

Typical refresh cycle: `make scrape && make ingest` (incremental – only new
documents are embedded; points of removed documents are deleted).

## Make targets

| Target                | Description                                                        |
|-----------------------|--------------------------------------------------------------------|
| `make up`             | Build images and start all long-running services                  |
| `make down`           | Stop everything (data is kept)                                    |
| `make restart`        | Restart running containers                                        |
| `make status`         | Container status                                                  |
| `make logs`, `logs-qdrant`, `logs-api` | Follow logs (Ctrl+C)                                 |
| `make scrape`         | Run the scraper. `ARGS="--start 2026-01-01 --end 2026-01-31"`     |
| `make collection`     | (Re)create the Qdrant collection. Deletes existing data (warning) |
| `make ingest`         | Index documents. `ARGS="--dry-run"` or `ARGS="--rebuild"`         |
| `make menu`           | Interactive management menu (alternative to the targets)          |
| `make mcp-test`       | Test the MCP server (list tools, health check, search)            |
| `make mcp`            | Print MCP registration snippets for MCP clients                   |
| `make build`          | Build images, pull Qdrant                                         |
| `make clean`          | Remove containers, keep the volume                                |
| `make purge`          | Remove containers AND data (destructive)                         |

The interactive menu (`python3 manage.py`) is a prompt-driven alternative to
the make targets, including a CLI search against the API.

## How search works

- **Chunks**: each PDF is split into chunks of ~1000 characters (150 overlap),
  word-boundary aligned; German hyphenation across PDF lines is joined.
- **Hybrid search**: dense vectors from Mistral `mistral-embed` (1024d,
  cosine) are fused with sparse BM25 vectors (fastembed `Qdrant/bm25`,
  German stopwords/stemmer; Qdrant computes IDF via `modifier: "idf"`) using
  RRF. Modes `hybrid` / `lexical` / `semantic` select the retrieval strategy.
- **Filters**: committee(s), document type(s) and meeting date range; multiple
  values within a field are OR-combined. Committee and date filter through
  the nested `found_in` array using Qdrant `nested` conditions.
- **Recency boost** (0–1): scores are multiplied by `1 + boost * 2^(-age_days/90)`
  based on the newest meeting date, so recent documents rank higher.
- **Schema**: `data/documents.schema.json` describes the export format; the
  collection's payload indexes are derived from it.

## MCP server

The MCP server (`mcp/`) exposes `search` (query, mode, filters, recency
boost) and `health` over stdio. Registration (run from the project directory):

```bash
vibe mcp add ratsinfo-search --transport stdio \
    --command docker --arg compose --arg run --arg --rm --arg -T --arg mcp
```

Other clients:

```json
{"mcpServers": {"ratsinfo-search": {"command": "docker", "args": ["compose", "run", "--rm", "-T", "mcp"]}}}
```

## Flenski (chat assistant)

Flenski answers citizen questions in German. The backend is an MCP *client*:
it spawns the MCP search server per request and exposes the `search` tool to
the Mistral chat model via function calling (agentic RAG, up to 4 tool
rounds). The system prompt includes today's date (Europe/Berlin) so relative
time expressions ("dieses Jahr") resolve into date filters. Every answer
shows its sources (links to the PDFs) and a collapsible trace of the executed
searches.

## Configuration

All settings live in `.env` (see `.env.example`): ports (`QDRANT_REST_PORT`,
`API_PORT`, `WEB_PORT`, `CHAT_PORT`), Qdrant collection parameters
(`QDRANT_COLLECTION`, `QDRANT_VECTOR_SIZE`, `QDRANT_DISTANCE`), Mistral
settings (`MISTRAL_API_KEY`, `MISTRAL_EMBED_MODEL`, `CHAT_MODEL`), BM25
language (`BM25_LANGUAGE`, default german) and chunking
(`CHUNK_SIZE`, `CHUNK_OVERLAP`).

## Project structure

```
├── scrape.py                  # meeting + PDF link scraper
├── scripts/
│   ├── create_collection.py   # Qdrant collection from the schema
│   └── ingest.py              # download, extract, chunk, embed, upsert
├── api/                       # FastAPI: /health, /search
├── web/                       # German search UI (static)
├── chat/                      # Flenski: FastAPI backend + static UI
├── mcp/                       # MCP server (search, health)
├── data/
│   ├── documents.json         # scraper output
│   ├── documents.schema.json  # JSON schema of the export
│   ├── ingest_state.json      # incremental ingest state
│   └── pdf_cache/             # downloaded PDFs
├── specs/hybrid-collection/   # spec and task tracking
├── manage.py                  # interactive management menu
└── docker-compose.yml
```

## Production

`.env.prod` contains a production configuration: all host ports are bound to
`127.0.0.1` only (nothing public) and moved out of common ranges to avoid
conflicts — Qdrant 16333/16334, API 18000, web 18081, Flenski 18082. Use it
for every make target:

```bash
make ENV_FILE=.env.prod up
make ENV_FILE=.env.prod scrape
make ENV_FILE=.env.prod ingest
```

The search UI calls the API same-origin (the web container proxies
`/search`, `/health`, `/docs`, `/openapi.json` to the api service), so the
stack works unchanged behind a host nginx.

A ready-to-use nginx server block for `flenski.hendrikgoebel.de` lives in
`deploy/nginx-flenski.conf` (deploy path on the server: `/opt/flenski`).
It routes:

| Path       | Service                  | Notes                                                |
|------------|---------------------------|------------------------------------------------------|
| `/`        | Flenski chat (UI + /chat) | `127.0.0.1:18082`                                    |
| `/api/...` | Search REST API          | `127.0.0.1:18000`, prefix stripped; `API_ROOT_PATH=/api` (set in `.env.prod`) fixes the OpenAPI docs URLs |
| `/mcp`     | MCP server (HTTP)        | `127.0.0.1:18083`, streamable HTTP for remote clients |

For the search UI instead, proxy `location /` to `http://127.0.0.1:18081`;
`/search` and `/health` work same-origin automatically. Qdrant
(16333/16334) stays internal — expose it via nginx only if you really need
to, and protect it if you do.

### MCP over HTTP

The MCP server runs in two modes: `stdio` (compose service `mcp`, spawned
per client connection, no port) and `streamable-http` (compose service
`mcp-http`, port `MCP_HTTP_PORT`, starts with `make up`). The server
validates the `Host` header (DNS rebinding protection) and allows
`127.0.0.1`/`localhost` by default (`MCP_ALLOWED_HOSTS` to extend); the
nginx config sends `Host: 127.0.0.1:18083` accordingly. Register the remote
server in an MCP client as: `https://flenski.hendrikgoebel.de/mcp`.

## Development notes

- The feature spec with requirements and verification records lives in
  `specs/hybrid-collection/spec.md` (R1–R11) and `tasks.md`.
- Vector dimension changes (embedding model change) require
  `make collection && make ingest ARGS=--rebuild`.
- A language change (`BM25_LANGUAGE`) also requires a full rebuild so the
  sparse vectors match the query tokenizer.
