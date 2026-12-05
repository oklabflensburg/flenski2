ENV_FILE ?= .env
# PROD=1 applies docker-compose.prod.yml on top of the base file: loopback-only
# ports (behind the host nginx) and API_ROOT_PATH=/api. Used on the server.
# Safety: a `.prod` marker file in the project root makes PROD the default,
# so a bare `make up`/`make collection`/`make ingest` on the server cannot
# recreate containers with public dev ports. (On the server: `touch .prod`.)
PROD ?= $(shell test -e .prod && echo 1 || echo 0)

# With PROD=1 the override file is applied on top of the base compose file
# (loopback-only ports, API_ROOT_PATH=/api).
ifeq ($(PROD),1)
COMPOSE := docker compose --env-file $(ENV_FILE) -f docker-compose.yml -f docker-compose.prod.yml
else
COMPOSE := docker compose --env-file $(ENV_FILE)
endif

QDRANT_URL := http://localhost:6333
API_URL    := http://localhost:8000
WEB_URL    := http://localhost:8081
CHAT_URL   := http://localhost:8082

.PHONY: help build up down restart status logs logs-qdrant logs-api scrape collection delete-collection ingest summary stats mcp mcp-test menu clean purge reset-pipeline

help: ## Show target names with description
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "Production (server, loopback ports behind nginx): make PROD=1 <target>"

menu: ## Interactive management menu (alternative to the individual targets)
	@python3 manage.py

build: ## Build all local images (api, chat, mcp, scraper), pull the Qdrant image
	$(COMPOSE) build --pull
	$(COMPOSE) pull qdrant

up: build ## Start Qdrant, the API, the search frontend and Flenski in the background
	$(COMPOSE) up -d
ifeq ($(PROD),1)
	@echo "Prod stack is running, loopback only (host nginx proxies to it):"
	@echo "  API 127.0.0.1:18000 · web 127.0.0.1:18081 · chat 127.0.0.1:18082"
	@echo "  MCP 127.0.0.1:18083 · Qdrant 127.0.0.1:16333 (dashboard at 16333/dashboard)"
else
	@echo "Qdrant is running: $(QDRANT_URL) (dashboard at $(QDRANT_URL)/dashboard)"
	@echo "API is running: $(API_URL) (docs at $(API_URL)/docs)"
	@echo "Statistics dashboard is running: $(API_URL)/ (JSON: $(API_URL)/stats)"
	@echo "Search frontend is running: $(WEB_URL)"
	@echo "Flenski chat is running: $(CHAT_URL)"
endif

down: ## Stop all containers (data is kept)
	$(COMPOSE) down

restart: ## Restart all running containers
	$(COMPOSE) restart

status: ## Show container status
	$(COMPOSE) ps

logs: ## Follow log output of all containers (Ctrl+C to exit)
	$(COMPOSE) logs -f

logs-qdrant: ## Follow Qdrant log output (Ctrl+C to exit)
	$(COMPOSE) logs -f qdrant

logs-api: ## Follow API log output (Ctrl+C to exit)
	$(COMPOSE) logs -f api

scrape: ## Run the scraper in Docker, writes data/documents.json (ARGS="--start 2026-01-01 --end 2026-01-31")
	$(COMPOSE) run --rm scraper scrape.py $(ARGS)

collection: ## (Re)create the Qdrant collection from data/documents.schema.json; deletes existing data
	$(COMPOSE) run --rm scraper scripts/create_collection.py

delete-collection: ## Delete the Qdrant collection and all its vectors (ARGS="--collection foo --yes")
	$(COMPOSE) run --rm scraper scripts/delete_collection.py $(ARGS)

ingest: ## Ingest all remaining documents from data/documents.json into Qdrant (ARGS="--dry-run --rebuild")
	$(COMPOSE) run --rm scraper scripts/ingest.py $(ARGS)

summary: ## Show ingest summary: documents downloaded and stored in Qdrant
	@python3 scripts/summary.py

stats: ## Show the statistics from the API as JSON (dashboard: API_URL/)
	@curl -fsS $(API_URL)/stats | python3 -m json.tool

mcp-test: ## Test the MCP server (stdio): list tools, health check, run a search
	$(COMPOSE) run --rm -T mcp python test_client.py

mcp: ## Show how to register the MCP server in an MCP client
	@echo "Run from the project directory, the server command is:"
	@echo "  docker compose run --rm -T mcp"
	@echo ""
	@echo "Vibe CLI:"
	@echo "  vibe mcp add ratsinfo-search --transport stdio \\"
	@echo "      --command docker --arg compose --arg run --arg --rm --arg -T --arg mcp"
	@echo ""
	@echo "Other MCP clients (config snippet):"
	@echo '  {"mcpServers":{"ratsinfo-search":{"command":"docker","args":["compose","run","--rm","-T","mcp"]}}}'

clean: down ## Remove containers, keep the volume
	$(COMPOSE) rm -f

purge: clean ## WARNING: remove containers AND volume (all data is lost)
	$(COMPOSE) down -v

reset-pipeline: ## WARNING: remove all pipeline files: documents.json, PDF cache, fastembed cache, ingest state (the Qdrant collection is kept)
	@echo "Removing pipeline files:"
	@echo "  data/documents.json   (scrape export)"
	@echo "  data/pdf_cache/       (downloaded PDFs)"
	@echo "  data/.cache/          (fastembed model cache)"
	@echo "  data/ingest_state.json (incremental ingest state)"
	@rm -rf data/pdf_cache data/.cache
	@rm -f data/documents.json data/ingest_state.json
	@echo "Done. Qdrant is untouched - run 'make collection' to also start with a fresh collection."
