.PHONY: help setup prepare-onnx up down seed lint format format-check lock-check typecheck test-unit test-frontend test-int check

help:
	@echo "Available targets:"
	@echo "  make setup         Sync root and isolated mcp_server virtual environments"
	@echo "  make prepare-onnx  Download/export Infinity ONNX models into .cache/infinity_onnx"
	@echo "  make up            Build and start Docker Compose stack (requires prepared ONNX cache)"
	@echo "  make down          Stop Docker Compose stack"
	@echo "  make seed          Seed initial workspace data and wait for RAG sync"
	@echo "  make lint          Run Ruff linter"
	@echo "  make format        Format codebase with Ruff"
	@echo "  make format-check  Verify Ruff formatting without modifying files"
	@echo "  make lock-check    Verify root and mcp_server uv.lock files are up to date"
	@echo "  make typecheck     Run mypy across app, mcp_server, migrations, and scripts"
	@echo "  make test-unit     Run unit test suite (including import isolation probes)"
	@echo "  make test-frontend Run static frontend ES module tests via Node"
	@echo "  make test-int      Run local in-process integration tests"
	@echo "  make check         Run lint + format-check + typecheck + test-unit + test-frontend"

setup:
	uv sync --frozen
	uv sync --directory mcp_server --frozen --no-install-project --no-dev

prepare-onnx:
	uv run --extra ml-prep python scripts/prepare_infinity_onnx.py

up:
	@if [ ! -d ".cache/infinity_onnx/bge-m3" ] || [ ! -d ".cache/infinity_onnx/bge-reranker-v2-m3" ]; then \
		echo "Missing ONNX model cache in .cache/infinity_onnx/{bge-m3,bge-reranker-v2-m3}."; \
		echo "Run 'make prepare-onnx' first."; \
		exit 1; \
	fi
	docker compose up -d --build

down:
	docker compose down

seed:
	uv run python scripts/seed_data.py --wait

lint:
	uv run ruff check .

format:
	uv run ruff format .

format-check:
	uv run ruff format --check .

lock-check:
	uv lock --check
	uv lock --directory mcp_server --check

typecheck:
	uv run mypy app migrations scripts
	uv run mypy --python-executable mcp_server/.venv/bin/python mcp_server

test-unit:
	uv run pytest tests/unit

test-frontend:
	node --test tests/frontend/*.test.mjs

test-int:
	uv run pytest tests/integration -m "not live_llm and not infra_chaos"

check: lint format-check typecheck test-unit test-frontend
