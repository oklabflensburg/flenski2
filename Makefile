ENV_FILE ?= .env
COMPOSE := docker compose --env-file $(ENV_FILE)
QDRANT_URL := http://localhost:6333
API_URL    := http://localhost:8000
WEB_URL    := http://localhost:8081
CHAT_URL   := http://localhost:8082

.PHONY: help build up down restart status logs logs-qdrant logs-api scrape collection ingest summary mcp mcp-test env-prod menu clean purge

help: ## Show target names with description
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "Use a different environment file with: make ENV_FILE=.env.prod <target>"

menu: ## Interactive management menu (alternative to the individual targets)
	@python3 manage.py

build: ## Build all local images (api, chat, mcp, scraper), pull the Qdrant image
	$(COMPOSE) build --pull
	$(COMPOSE) pull qdrant

up: build ## Start Qdrant, the API, the search frontend and Flenski in the background
	$(COMPOSE) up -d
	@echo "Qdrant is running: $(QDRANT_URL) (dashboard at $(QDRANT_URL)/dashboard)"
	@echo "API is running: $(API_URL) (docs at $(API_URL)/docs)"
	@echo "Search frontend is running: $(WEB_URL)"
	@echo "Flenski chat is running: $(CHAT_URL)"

# Deploying with the prod env regenerates .env.prod from the versioned
# template first, so the server copy can never drift from the repo.
ifeq ($(ENV_FILE),.env.prod)
up: env-prod
endif

env-prod: ## Regenerate .env.prod from .env.prod.example + .env.prod.secret (secrets stay off git)
	@test -f .env.prod.example || { echo "Missing .env.prod.example"; exit 1; }
	@test -f .env.prod.secret || { echo "Missing .env.prod.secret — create it on the server with MISTRAL_API_KEY=..."; exit 1; }
	@cat .env.prod.example > .env.prod
	@echo "" >> .env.prod
	@echo "# --- server secret (.env.prod.secret) ---" >> .env.prod
	@cat .env.prod.secret >> .env.prod
	@chmod 600 .env.prod
	@echo ".env.prod regenerated from .env.prod.example + .env.prod.secret"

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

ingest: ## Ingest data/documents.json into Qdrant (ARGS="--start 2026-01-01 --end 2026-01-31 --dry-run --rebuild --all"; default period: last 7 days until today)
	$(COMPOSE) run --rm scraper scripts/ingest.py $(ARGS)

summary: ## Show ingest summary: documents downloaded and stored in Qdrant
	@python3 scripts/summary.py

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
