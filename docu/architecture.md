# Flenski – Architecture: Data Flow and Service Interactions

This document describes how data is collected, processed, and served, and how
the apps and APIs interact with each other at runtime.

- [1. Data collection & processing (batch pipeline)](#1-data-collection--processing-batch-pipeline)
- [2. Runtime: how the apps and APIs interact](#2-runtime-how-the-apps-and-apis-interact)

## 1. Data collection & processing (batch pipeline)

```mermaid
flowchart TB
    subgraph sources["Data source"]
        RATS[ratsinfo.flensburg.de<br/>SD.NET RIM: meetings + PDF links]
        DOCS["Session PDFs (Vorlagen, Protokolle)<br/>linked from the meeting pages"]
    end

    subgraph batch["Batch pipeline (cron / make)"]
        SCRAPE["scrape.py<br/>(make scrape)"] -->|"meetings + PDF URLs<br/>data/documents.json"| INGEST["scripts/ingest.py<br/>(make ingest)"]
        INGEST -->|"download PDFs<br/>(cache in data/pdf_cache/)"| EXTRACT["extract text<br/>(German hyphenation joined)"]
        EXTRACT --> CHUNK["chunk ~1000 chars<br/>150 overlap, word-aligned"]
        CHUNK --> EMB["embed each chunk<br/>dense: Mistral mistral-embed<br/>sparse: fastembed BM25"]
        EMB --> UPSERT["upsert into Qdrant<br/>incremental via<br/>data/ingest_state.json"]
        CREATE["scripts/create_collection.py<br/>(make collection — destructive)"]
    end

    subgraph store["Storage"]
        QDRANT[("Qdrant collection<br/>hybrid dense + sparse<br/>+ payload indexes")]
        RSSDIR[("data/rss/<br/>feed XML + archive/<br/>+ index.json")]
    end

    RATS --> SCRAPE
    DOCS --> INGEST
    CREATE --> QDRANT
    UPSERT --> QDRANT

    subgraph digest["Digest pipeline (make rss / cron)"]
        GENRSS["scripts/generate_rss.py<br/>(rss container, thin client)"]
        GENRSS -->|"POST /digest<br/>bearer token"| API["api / FastAPI"]
        API -->|"1. research with chat model<br/>via POST /search (in-process)"| API
        API -->|"2. translate summary<br/>de → da/en/fr (Mistral)"| API
        API -.->|"structured digest<br/>per period + language"| GENRSS
        GENRSS -->|"render & write feeds<br/>+ archive entries"| RSSDIR
    end

    MISTRAL[["Mistral API<br/>embeddings, chat model,<br/>translations"]]
    EMB -.->|"dense vectors"| MISTRAL
    API -.->|"digest research + translation"| MISTRAL
```

### Step by step

1. **Scrape** — `scrape.py` (`make scrape`) reads meetings and document/PDF
   links from ratsinfo.flensburg.de (SD.NET RIM) into `data/documents.json`.
2. **Download & extract** — `scripts/ingest.py` (`make ingest`) downloads the
   linked session PDFs (cached in `data/pdf_cache/`, large ones in
   `data/pdf_cache/large/` and skipped) and extracts their text, joining
   German hyphenation.
3. **Chunk** — text is split into chunks of ~1000 characters with 150
   characters overlap, aligned to word boundaries.
4. **Embed (hybrid)** — every chunk gets a dense vector (Mistral
   `mistral-embed`) and a sparse BM25 vector (fastembed, German).
5. **Upsert** — chunks land in the Qdrant collection (schema from
   `data/documents.schema.json`), incrementally tracked via
   `data/ingest_state.json`.
6. **Digest generation** — on its own cron schedule per period
   (`scripts/generate_rss.py`), the `rss` container calls the API's guarded
   `POST /digest`: the API researches the period's council activity with the
   chat model over `POST /search` (in-process) and translates the structured
   summary into the publish languages (da/en/fr). The thin client renders and
   writes the feed XML files and archive entries into `data/rss/` — it never
   talks to Mistral itself.

## 2. Runtime: how the apps and APIs interact

```mermaid
flowchart LR
    subgraph users["User-facing apps"]
        WEBUI["web container<br/>German search UI<br/>(static, nginx)"]
        CHATUI["chat container<br/>Flenski chat backend + UI"]
        NEWS["news container<br/>FlensNews PWA<br/>(Vue 3)"]
    end

    subgraph backend["Backend services"]
        API["api container — FastAPI<br/>POST /search (hybrid RRF, filters,<br/>recency boost)<br/>POST /digest (token-guarded)<br/>GET /health, /stats"]
        MCP["mcp / mcp-http container<br/>MCP server: search, health<br/>(stdio per request + HTTP :8003)"]
        QDRANT[("Qdrant<br/>:6333 REST / :6334 gRPC")]
        STATS[("data/stats.db<br/>SQLite, 90-day prune<br/>questions never stored")]
    end

    subgraph staticdata["Static data (volume mounts)"]
        RSS[("data/rss/<br/>served by web & news<br/>at /rss/")]
    end

    MISTRAL[["Mistral API"]]

    USER((Citizen)) --> WEBUI
    USER --> CHATUI
    USER --> NEWS

    WEBUI -->|"/search (proxied)"| API
    NEWS -->|"same-origin fetch<br/>feed XML + archive"| RSS

    CHATUI -->|"spawns MCP server per request,<br/>exposes search tool (≤4 rounds)"| MCP
    CHATUI -->|"function calling,<br/>answers in selected language"| MISTRAL
    CHATUI -.->|"health check"| API
    MCP -->|"POST /search"| API

    API -->|"hybrid query (dense+sparse)"| QDRANT
    API -->|"request tracking"| STATS
    API -.->|"digest research & translation"| MISTRAL
```

### Key points

- **Everything originates from ratsinfo.flensburg.de**: `scrape.py` collects
  meetings and document links; the ingest downloads the PDFs and turns them
  into hybrid chunks (Mistral dense + fastembed BM25 sparse) in Qdrant.
- **The API is the single hub**: the web UI, chat backend, MCP server, and RSS
  generator all talk to FastAPI; only the API touches Qdrant and (for digests)
  Mistral.
- **Two token-consuming paths**: chat (function calling with the MCP `search`
  tool) and the digest pipeline (`POST /digest` does research over
  `/search` plus translations). FlensNews itself never calls an LLM — it only
  reads pre-generated, pre-translated XML from `data/rss/`.
- **Mistral embed is used at ingest time**, the chat model at runtime (chat
  answers and digest research/translation).
