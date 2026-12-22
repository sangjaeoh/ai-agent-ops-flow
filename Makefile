.PHONY: help up down seed lint format typecheck test-unit test-int check

help:
	@echo "Available targets:"
	@echo "  make up         Build and start Docker Compose stack"
	@echo "  make down       Stop Docker Compose stack"
	@echo "  make seed       Seed initial workspace data and wait for RAG sync"
	@echo "  make lint       Run Ruff linter"
	@echo "  make format     Format codebase with Ruff"
	@echo "  make typecheck  Run mypy across app, mcp_server, and migrations"
	@echo "  make test-unit  Run unit test suite (including import isolation probes)"
	@echo "  make test-int   Run local in-process integration tests"
	@echo "  make check      Run lint + typecheck + test-unit"

up:
	docker compose up -d --build

down:
	docker compose down

seed:
	uv run python scripts/seed_data.py --wait

lint:
	uv run ruff check .

format:
	uv run ruff format .

typecheck:
	uv run mypy app mcp_server migrations

test-unit:
	uv run pytest tests/unit

test-int:
	uv run pytest tests/integration -m "not live_llm and not multi_replica and not infra_chaos"

check: lint typecheck test-unit
