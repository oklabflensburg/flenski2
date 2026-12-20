# AGENTS.md

Flenski – Ratsinformationssystem Flensburg: council documents from
ratsinfo.flensburg.de are scraped, chunked, embedded (hybrid: Mistral
`mistral-embed` dense + fastembed BM25 sparse) and upserted into a Qdrant
collection, then served through a FastAPI search API, a German static web UI,
an AI chat assistant (Flenski, MCP client + Mistral function calling) and an
MCP server.

Everything is user-facing German where visible to citizens (web UI,
chat, news) — with de/da/en/fr/ar/uk as supported answer/publish languages
for the chat, the RSS digests and FlensNews (chosen via UI switchers);
code, identifiers and comments are English. Match that.

## Architecture

```
scrape.py ──▶ data/documents.json ──▶ scripts/ingest.py ──▶ Qdrant (hybrid)
                                                              │
                 ┌────────────────────────────────────────────┼─────────┐
                 ▼                        ▼                   ▼         ▼
             api/ (FastAPI)         web/ (nginx, static)   chat/      mcp/
             /search, /stats,       search UI              AI chat     MCP server
             /digest (digest          │ (fetches /api)  (MCP client)  (stdio/http)
             pipeline: research
             + translations)
                 ▲         │
                 │         │ data/rss/feed_<period>[_<lang>].xml
                 └── make rss (thin API client, writes the feeds)
                                │
             news/ (nginx: FlensNews PWA, fetches /rss/ same-origin)
```

- `scrape.py` – scrapes meetings + PDF links (SD.NET RIM) into `data/documents.json`.
- `scripts/` – `create_collection.py`, `delete_collection.py`, `ingest.py`
  (download → extract → chunk → embed → upsert, incremental via
  `data/ingest_state.json`), `build_index_stats.py`, `generate_rss.py`
  (thin client of the API's `POST /digest`: requests the digests and
  renders/writes the feed files, never talks to Mistral itself. Params:
  `--period` — daily, weekly, monthly — `--language` — de/da/en/fr/ar/uk,
  default all; German `feed_<period>.xml`, translations
  `feed_<period>_<lang>.xml` — and `--backfill`, which re-archives
  entries missing publish languages. Output into `data/rss/`, served
  statically by the web container — publicly at
  `rssflenski.hendrikgoebel.de`, no basic auth; run via cron with its
  own schedule per period — daily every morning, weekly on Monday
  morning, monthly on the 1st of the month — see
  `scripts/generate_rss.py`). Every generated digest is archived per
  language (`data/rss/archive/<period>[/lang]/<period>-<start>.xml`
  plus `index.json`, newest first, entries carry a `files` language
  map and a legacy German `file` key), which FlensNews uses for its
  time navigation.
- `api/` – FastAPI: `POST /search` (hybrid/lexical/semantic modes, filters,
  recency boost), `POST /digest` (the RSS digest pipeline: research with
  the chat model over the same search, executed in-process, plus the
  translations into the publish languages — all Mistral requests of the
  digest pipeline happen here; bearer-token guarded via `MCP_AUTH_TOKEN`),
  `/health`, `/stats` dashboard. Request tracking in
  `api/stats/tracking.py`, SQLite at `data/stats.db` (pruned after 90 days; chat
  questions are never stored).
- `web/` – static German search UI served by nginx, proxies the API.
- `news/` – FlensNews: mobile-first news PWA (Vue 3 + PrimeVue,
  Vite build runs inside the Docker image build). Displays the RSS
  digests with source-document links, plus a time navigation over the
  digest archive; a language switcher (de/da/en/fr/ar/uk; Arabic switches the UI to
  right-to-left) localizes the UI
  and switches the fetched digest files — every digest is stored in
  all publish languages (see `--backfill`), so the site never
  translates anything itself and no view consumes LLM tokens; a
  German fallback only covers archive entries that predate their
  language variants and were never backfilled. Its nginx container mounts
  `data/rss` at `/rss/` so the app fetches everything same-origin
  (no CORS). Public at
  `flensnews.hendrikgoebel.de`, no basic auth (site file:
  `deploy/nginx-flensnews.conf`).
- `chat/` – Flenski backend: spawns the MCP server per request, exposes
  `search` to the Mistral chat model (agentic RAG, ≤4 tool rounds);
  answers in the UI-selected language (de/da/en/fr/ar/uk) via the system
  prompt plus per-round language reminders — searches stay German.
  `chat/rag.py` holds the prompt/tool/MCP machinery; the RSS digest
  pipeline no longer lives here (see `api/` and
  `scripts/generate_rss.py`).
- `mcp/` – MCP server (`search`, `health`), stdio via `docker compose run`,
  streamable HTTP via the `mcp-http` service.
- `specs/hybrid-collection/` – spec and task tracking (spec-driven workflow).
- `manage.py` – interactive management menu.

## Running everything

Docker Compose is the only supported runtime; there is no local venv flow.
`.env` (gitignored, see `.env.example`) holds only secrets —
`MISTRAL_API_KEY` and `MCP_AUTH_TOKEN` (bearer token for the MCP endpoint);
every other setting is versioned in `docker-compose.yml` /
`docker-compose.prod.yml`. Never commit `.env` or real keys.

Common commands (all via `make`):

```bash
make up           # build + start Qdrant, API, web, chat, FlensNews
make scrape       # scrape into data/documents.json (ARGS="--start 2026-01-01 --end 2026-01-31")
make collection    # (re)create Qdrant collection — DELETES existing data
make ingest       # index documents (ARGS="--dry-run" / "--rebuild")
make stats        # JSON from the API /stats
make mcp-test     # exercise the MCP server
make down         # stop everything (data kept)
```

Typical refresh cycle: `make scrape && make ingest`.

## Conventions and gotchas

- **Deploy on push**: pushing to `main` triggers `.github/workflows/deploy.yml`,
  which resets `/opt/flenski` on the production server to `origin/main` and runs
  `make PROD=1 up`. Never push to `main` casually; never commit settings that
  should be prod-only — they go live on the next deploy.
- `docker-compose.prod.yml` (applied with `PROD=1`) binds all ports to
  `127.0.0.1` behind the host nginx and sets `API_ROOT_PATH=/api`. Production
  must stay loopback-only; the deploy fails if a container listens publicly.
- `make collection`, `make reset` and `make purge` are destructive (delete
  vectors / data). `make reset` deletes the collection and clears all pipeline
  files (documents.json, PDF cache, fastembed cache, ingest state).
- Qdrant payload indexes and the collection schema derive from
  `data/documents.schema.json` — change the scraper export format there first,
  then `create_collection.py`, then ingest.
- Search behavior to preserve when editing ingest/search: chunks ~1000 chars /
  150 overlap (word-boundary aligned, German PDF hyphenation joined), RRF fusion
  of dense + sparse vectors, nested `found_in` filters, recency boost
  `1 + boost * 2^(-age_days/90)`.
- The chat backend resolves relative German time expressions using today's
  date (Europe/Berlin) injected into the system prompt — keep that.
- There is no test suite; verify changes by running the relevant service and
  exercising it (`make mcp-test`, `make stats`, the search UI, or `curl` the
  API endpoints). `make logs-api` / `logs-qdrant` help debugging.
- Keep the README's Make-target table and service overview in sync when you
  change the Makefile or compose services — the README is the main docs.
