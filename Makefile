.PHONY: help setup setup-python setup-web prepare-onnx up down seed gen-openapi lint format format-check lock-check typecheck test-unit test-frontend build-frontend smoke-frontend test-int check

help:
	@echo "Available targets:"
	@echo "  make setup          Sync Python (root + mcp_server) and Next.js web dependencies"
	@echo "  make setup-python   Sync root and isolated mcp_server virtual environments"
	@echo "  make setup-web      Install Next.js web dependencies cleanly via npm ci"
	@echo "  make prepare-onnx   Download/export Infinity ONNX models into .cache/infinity_onnx"
	@echo "  make up             Build and start Docker Compose stack (requires prepared ONNX cache)"
	@echo "  make down           Stop Docker Compose stack"
	@echo "  make seed           Seed initial workspace data and wait for RAG sync"
	@echo "  make gen-openapi    Export FastAPI OpenAPI schema and regenerate web TypeScript types"
	@echo "  make lint           Run Ruff linter"
	@echo "  make format         Format codebase with Ruff"
	@echo "  make format-check   Verify Ruff formatting without modifying files"
	@echo "  make lock-check     Verify Python (root + mcp_server) and web lockfile parity"
	@echo "  make typecheck      Run mypy across app, mcp_server, migrations, and scripts"
	@echo "  make test-unit      Run unit test suite (including import isolation probes)"
	@echo "  make test-frontend  Verify OpenAPI/TS parity, TS strict, ESLint, and Vitest suite"
	@echo "  make build-frontend Build Next.js standalone production bundle"
	@echo "  make smoke-frontend Run live standalone Next.js server security/SSE smoke checks"
	@echo "  make test-int       Run local in-process integration tests"
	@echo "  make check          Run lint + format-check + typecheck + test-unit + test-frontend"

setup-python:
	uv sync --frozen
	uv sync --directory mcp_server --frozen --no-install-project --no-dev

setup-web:
	npm --prefix web ci

setup: setup-python setup-web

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

gen-openapi:
	uv run python -m scripts.export_openapi
	npm --prefix web run gen:api

lint:
	uv run ruff check .

format:
	uv run ruff format .

format-check:
	uv run ruff format --check .

lock-check:
	uv lock --check
	uv lock --directory mcp_server --check
	node web/scripts/check-lockfile.mjs

typecheck:
	uv run mypy app migrations scripts
	uv run mypy --python-executable mcp_server/.venv/bin/python mcp_server

test-unit:
	uv run pytest tests/unit

test-frontend:
	uv run python -m scripts.export_openapi --check
	npm --prefix web run check:api
	npm --prefix web run typecheck
	npm --prefix web run lint
	npm --prefix web run test

build-frontend:
	npm --prefix web run build

smoke-frontend:
	npm --prefix web run smoke

test-int:
	uv run pytest tests/integration -m "not live_llm and not infra_chaos"

check: lint format-check typecheck test-unit test-frontend
