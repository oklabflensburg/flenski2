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
| API       | http://localhost:8000 (docs: `/docs`)  | Search API (`POST /search`), health check, statistics dashboard (`/`, JSON: `GET /stats`) |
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
- Statistics dashboard: http://localhost:8000/ (JSON: `GET /stats`)
- API docs: http://localhost:8000/docs
- Qdrant dashboard: http://localhost:6333/dashboard

Typical refresh cycle: `make scrape && make ingest` (incremental – only new
documents are embedded; data accumulates across runs, points are never
deleted). Multiple runs with different date ranges add up: documents from
earlier exports stay indexed because the ingest tracks processed URLs in
`data/ingest_state.json`, not the current export.

Additional documents can be pulled in from the site's full-text search
(Recherche): `make recherche ARGS="--terms twedtinger"` scrapes all PDF
documents of a search query and merges them into `data/documents.json`
(new `found_in` context, scope `recherche`); index them with `make ingest`.
Note that `make scrape` rewrites `data/documents.json` with the calendar
export only – re-run `make recherche` afterwards.

### Automatic refresh (cron)

`scripts/cron_refresh.sh` runs the whole refresh cycle unattended: it
scrapes a window of the last 7 days (`cron_refresh.sh 30` for a longer
window, so documents published late for a meeting are still found),
ingests everything new and regenerates the weekly RSS digest. On the
server, run it nightly as the deploy user:

```cron
0 3 * * * cd /opt/flenski && ./scripts/cron_refresh.sh
```

Every run logs itself into `log/`: the full output goes to
`log/cron_refresh_<timestamp>.log` (one file per run, the oldest 30 are
pruned automatically) and one summary line per run is appended to
`log/cron_refresh.log`. No crontab redirect is needed. The pipeline
scripts log their runs there as well (`scrape_*.log`, `recherche_*.log`,
`ingest_*.log`, via `scripts/runlog.py`), so manual `make scrape` /
`make ingest` runs leave the same trace. Container logs stay with
Docker (`make logs`) and rotate at 10 MB × 3 files per service.

Only one ingest can run at a time: the ingest takes a lock file
(`data/ingest.lock`) and a second run — cron or manual — refuses to
start while one is running, so overlapping runs are safe. Skipped
documents are picked up by the next run. A lock left behind by a
killed run is replaced automatically after 24 hours.

## Statistics dashboard

The API serves a small statistics dashboard at `http://localhost:8000/`
(JSON API: `GET /stats`). It shows how many documents and chunks are
indexed and over which meeting dates, the state of the ingest pipeline
(scraped, downloaded, downloaded-but-not-yet-ingested, still pending),
and the tracked requests: every search
(web UI and MCP) and every Flenski chat turn with duration, status and
Mistral token usage (prompt/completion tokens for chat turns, embedding
tokens for searches). Ingest runs report their embedding token usage as
well (shown in the pipeline section and in the request log). The request
log lives in `data/stats.db` (SQLite, entries are pruned after 90 days);
chat questions themselves are never stored. In production the dashboard
is reachable at `https://flenski.hendrikgoebel.de/stats/`
(JSON there: `/api/stats`). The index numbers (documents, chunks,
period, months, types, committees) come from a cache file
(`data/index_stats.json`) that the ingest rebuilds from the Qdrant
collection at the end of every run — since ingests accumulate across
exports, only the collection knows what is indexed. Rebuild it manually
with `make index-stats`.

## Make targets

| Target                | Description                                                        |
|-----------------------|--------------------------------------------------------------------|
| `make up`             | Build images and start all long-running services                  |
| `make down`           | Stop everything (data is kept)                                    |
| `make restart`        | Restart running containers                                        |
| `make status`         | Container status                                                  |
| `make logs`, `logs-qdrant`, `logs-api` | Follow logs (Ctrl+C)                                 |
| `make scrape`         | Run the scraper. `ARGS="--start 2026-01-01 --end 2026-01-31"`     |
| `make recherche`      | Scrape the documents of a search query and merge them into `documents.json`. `ARGS="--terms twedtinger"` |
| `make collection`     | (Re)create the Qdrant collection. Deletes existing data (warning) |
| `make reset`          | WARNING: delete the Qdrant collection and all pipeline files: `documents.json`, PDF cache, fastembed cache, ingest state |
| `make ingest`         | Index documents. `ARGS="--dry-run"` or `ARGS="--rebuild"`         |
| `make index-stats`    | Rebuild the index statistics cache from the Qdrant collection    |
| `make rss`            | Generate the RSS digests into `data/rss/feed_<period>.xml`. `ARGS="--period daily"` (default: daily, weekly, monthly) |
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

### RSS feeds (Tages-, Wochen- und Monatsrückblick)

The RSS digests are generated as **static files** by a cron job —
there is no web endpoint that generates them. `make rss` (or step 3 of
`scripts/cron_refresh.sh`) asks the chat model which meetings, topics,
motions (Anträge) and decisions (Beschlüsse) a time window brought; the
model researches the question with the same agentic search as the chat,
returns a **structured** digest (JSON schema enforced by Mistral's
structured output) and the result is rendered as RSS 2.0 — one summary
item plus one item per meeting — into `data/rss/`
(`scripts/generate_rss.py`, library in `chat/rss.py`).

The period is a parameter (`ARGS="--period daily"` for a single feed,
default: all three):

| Feed            | File                      | Window        |
|-----------------|---------------------------|---------------|
| Tagesrückblick  | `data/rss/feed_daily.xml`   | last day      |
| Wochenrückblick | `data/rss/feed_weekly.xml`  | last 7 days   |
| Monatsrückblick | `data/rss/feed_monthly.xml` | last 30 days  |

The web container serves those files statically at `/rss/`
(locally e.g. `http://localhost:8081/rss/feed_weekly.xml`). In
production they are reachable on their own public subdomain
**https://rssflenski.hendrikgoebel.de** without basic auth — RSS readers
cannot log in, and the digests are generated exclusively from public
council documents: `/daily.xml`, `/weekly.xml` and `/monthly.xml` (the
root and `/feed.xml` serve the weekly digest). Only the finished files
are public; the generator itself is not exposed over HTTP.
`FEED_BASE_URL` (default `https://rssflenski.hendrikgoebel.de`) sets the
public URL the feeds use for their self-reference.

## Configuration

All settings live in `.env` (see `.env.example`): ports (`QDRANT_REST_PORT`,
`API_PORT`, `WEB_PORT`, `CHAT_PORT`), Qdrant collection parameters
(`QDRANT_COLLECTION`, `QDRANT_VECTOR_SIZE`, `QDRANT_DISTANCE`), Mistral
settings (`MISTRAL_API_KEY`, `MISTRAL_EMBED_MODEL`, `CHAT_MODEL`), BM25
language (`BM25_LANGUAGE`, default german), chunking
(`CHUNK_SIZE`, `CHUNK_OVERLAP`) and the large-PDF skip threshold
(`LARGE_PDF_MB`, default 10: bigger PDFs land in `data/pdf_cache/large/`
and are not ingested).

## Project structure

```
├── scrape.py                  # meeting + PDF link scraper
├── scrape_recherche.py        # search-query (Recherche) PDF scraper, merges into the export
├── scripts/
│   ├── build_index_stats.py   # index statistics cache from the Qdrant collection
│   ├── create_collection.py   # Qdrant collection from the schema
│   ├── cron_refresh.sh        # cron entry point: scrape + ingest, logs each run into log/
│   ├── delete_collection.py   # delete the Qdrant collection
│   ├── ingest.py              # download, extract, chunk, embed, upsert
│   └── runlog.py              # mirrors script output into log/<script>_<timestamp>.log
├── api/                       # FastAPI: /health, /search
├── web/                       # German search UI (static)
├── chat/                      # Flenski: FastAPI backend + static UI
├── mcp/                       # MCP server (search, health)
├── data/
│   ├── documents.json         # scraper output
│   ├── documents.schema.json  # JSON schema of the export
│   ├── ingest_state.json      # incremental ingest state
│   └── pdf_cache/             # downloaded PDFs, deleted after successful ingest (large/: skipped, >10 MB)
├── log/                       # run logs: cron_refresh, scrape, recherche, ingest (gitignored)
├── specs/hybrid-collection/   # spec and task tracking
├── manage.py                  # interactive management menu
└── docker-compose.yml
```

## Production

There is exactly **one env file, `.env`** (dev and prod): it holds only
`MISTRAL_API_KEY`, is gitignored and never committed. Everything else is
versioned in git: defaults live in `docker-compose.yml`, and the production
differences — all host ports bound to `127.0.0.1` only (nothing public) and
moved out of common ranges (Qdrant 16333/16334, API 18000, web 18081, Flenski
18082, MCP 18083) plus `API_ROOT_PATH=/api` — live in the override file
`docker-compose.prod.yml`, applied with `make PROD=1 <target>`. Port/settings
changes just need a commit and push — the next deploy applies them, and the
server config can never drift from the repo.

One-time setup on the server (`/opt/flenski`):

```bash
printf 'MISTRAL_API_KEY=your-key-here\n' > .env
chmod 600 .env
make PROD=1 up
```

Use `PROD=1` for every make target on the server:

```bash
make PROD=1 up
make PROD=1 scrape
make PROD=1 ingest
```

Safety net: create the marker file `touch .prod` on the server once.
Make then applies the production override by default, so a bare
`make up`/`make collection`/`make ingest` cannot accidentally recreate
containers with public dev ports (`PROD=0` still forces dev).

The search UI calls the API same-origin (the web container proxies
`/search`, `/health`, `/docs`, `/openapi.json` to the api service), so the
stack works unchanged behind a host nginx.

A ready-to-use nginx server block for `flenski.hendrikgoebel.de` lives in
`deploy/nginx-flenski.conf` (deploy path on the server: `/opt/flenski`).
It routes:

| Path       | Service                  | Notes                                                |
|------------|---------------------------|------------------------------------------------------|
| `/`        | Flenski chat (UI + /chat) | `127.0.0.1:18082`                                    |
| `/search`  | Search web UI            | `127.0.0.1:18081`, prefix stripped; `GET /search` redirects to `/search/` (UI page), `POST /search` goes to the API |
| `/stats`   | Statistics dashboard     | `127.0.0.1:18000`, prefix stripped; redirects to `/stats/` (page); the JSON the dashboard polls is `/stats/stats` |
| `/api/...` | Search REST API          | `127.0.0.1:18000`, prefix stripped; `API_ROOT_PATH=/api` (set in `docker-compose.prod.yml`) fixes the OpenAPI docs URLs |
| `/mcp`     | MCP server (HTTP)        | `127.0.0.1:18083`, streamable HTTP for remote clients |

The same file also contains a second server block for the public RSS
subdomain `rssflenski.hendrikgoebel.de` (no basic auth): it serves only
the statically generated feed file from the web container
(`/rss/feed.xml`).

The search UI is mounted under `/search`: the prefix is stripped and the
request goes to the web container, which serves the static files at `/`.
Because the UI calls its API same-origin (`POST /search`), the exact
location `/search` splits by method — GET/HEAD redirect to the page at
`/search/`, everything else is passed to the web container, which proxies
it to the api service.

The whole site (chat, search UI, API, stats, Qdrant) is behind HTTP
basic auth, declared once at server level in the nginx config. The
credentials live in `/etc/nginx/.htpasswd_flenski` on the server (created
with `sudo htpasswd -c /etc/nginx/.htpasswd_flenski <user>`; one user for
everything). Browsers ask once and then send the credentials with every
request; API clients must send an `Authorization` header.

The one exception is the MCP endpoint `/mcp`: MCP clients cannot do HTTP
basic auth (per the MCP spec they answer a 401 with OAuth discovery and
ask for a bearer token), so that location opts out of the basic auth.
Instead the MCP server itself requires a bearer token: `MCP_AUTH_TOKEN`
is set in `.env` on the server, and MCP clients send
`Authorization: Bearer <token>` — when a client asks for a token after
connecting, paste that value.

The Qdrant dashboard is exposed at `/qdrant/dashboard`. Important: the
dashboard SPA calls the Qdrant REST API (`/collections`, `/readyz`,
`/cluster/...`) at the domain root — it does NOT respect the `/qdrant`
prefix — so nginx routes those REST paths to Qdrant as well.
The full, versioned nginx server block lives in `deploy/nginx-flenski.conf`.

### URLs and endpoints in production

Everything public is served over HTTPS at `https://flenski.hendrikgoebel.de`
(plain HTTP redirects to HTTPS). **All of the URLs below require HTTP basic
auth** — non-browser clients (curl, MCP clients) must send an
`Authorization` header:

| URL | What it is | Method |
|-----|------------|--------|
| `/` | Flenski chat UI (static frontend) | GET |
| `/chat` | Flenski chat backend (UI calls this) | POST |
| `https://rssflenski.hendrikgoebel.de/daily.xml`, `/weekly.xml`, `/monthly.xml` | RSS digests (static files, own subdomain, **no basic auth**; the root and `/feed.xml` serve the weekly digest) | GET |
| `/search` | Search web UI (`/search` redirects to `/search/`; `POST /search` is the UI's same-origin API call) | GET/POST |
| `/stats` | Statistics dashboard (`/stats` redirects to `/stats/`) | GET |
| `/api/health` | Search API health check | GET |
| `/api/search` | Hybrid search (BM25 + vector) | POST |
| `/api/stats` | Statistics as JSON (what the dashboard polls) | GET |
| `/api/docs` | Search API Swagger UI | GET |
| `/api/openapi.json` | Search API OpenAPI schema | GET |
| `/mcp` | MCP server, streamable HTTP (for MCP clients, not a browser page) | POST |
| `/qdrant/dashboard` | Qdrant dashboard | GET |

The `/api` prefix is stripped by nginx before the request reaches the API
container; `API_ROOT_PATH=/api` (set in `docker-compose.prod.yml`) makes the generated
docs URLs correct.

Not reachable from outside (bound to `127.0.0.1` on the server — use them
via SSH port forwarding, e.g. `ssh -L 16333:127.0.0.1:16333 ...`):

| URL | What it is |
|-----|------------|
| `http://127.0.0.1:18000` | Search API direct (no `/api` prefix) |
| `http://127.0.0.1:18081` | Search web UI |
| `http://127.0.0.1:18082` | Flenski chat UI + backend direct |
| `http://127.0.0.1:18083/mcp` | MCP server direct |
| `http://127.0.0.1:16333` | Qdrant REST API and dashboard (`/dashboard`) |
| `127.0.0.1:16334` | Qdrant gRPC |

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
