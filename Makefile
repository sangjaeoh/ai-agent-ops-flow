.PHONY: help setup setup-python setup-web prepare-onnx up down seed gen-openapi lint format format-check lock-check typecheck test-unit test-frontend build-frontend smoke-frontend test-int check

help:
	@echo "Available targets:"
	@echo "  make setup          Sync Python (workspace + ops-mcp) and Next.js web dependencies"
	@echo "  make setup-python   Sync uv workspace and isolated backend/ops/mcp virtual environments"
	@echo "  make setup-web      Install Next.js web dependencies cleanly via npm ci"
	@echo "  make prepare-onnx   Download/export Infinity ONNX models into .cache/infinity_onnx"
	@echo "  make up             Build and start Docker Compose stack (requires prepared ONNX cache)"
	@echo "  make down           Stop Docker Compose stack"
	@echo "  make seed           Seed initial workspace data and wait for RAG sync"
	@echo "  make gen-openapi    Export FastAPI OpenAPI schema and regenerate web TypeScript types"
	@echo "  make lint           Run Ruff linter"
	@echo "  make format         Format codebase with Ruff"
	@echo "  make format-check   Verify Ruff formatting without modifying files"
	@echo "  make lock-check     Verify Python (workspace + ops-mcp) and web lockfile parity"
	@echo "  make typecheck      Run mypy across workspace packages, ops-mcp, db-migrations, and tools"
	@echo "  make test-unit      Run module unit tests, ops-mcp isolated tests, and global guardrails"
	@echo "  make test-frontend  Verify OpenAPI/TS parity, TS strict, ESLint, and Vitest suite"
	@echo "  make build-frontend Build Next.js standalone production bundle"
	@echo "  make smoke-frontend Run live standalone Next.js server security/SSE smoke checks"
	@echo "  make test-int       Run local in-process integration tests"
	@echo "  make check          Run lint + format-check + typecheck + test-unit + test-frontend"

setup-python:
	uv sync --frozen --all-packages
	uv sync --directory backend/ops/mcp --frozen

setup-web:
	npm --prefix frontend/web ci

setup: setup-python setup-web

prepare-onnx:
	uv run --frozen --group ml-prep python tools/prepare_infinity_onnx.py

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
	uv run --frozen --all-packages python tools/seed_data.py --wait

gen-openapi:
	uv run --frozen --all-packages python -m tools.export_openapi
	npm --prefix frontend/web run gen:api

lint:
	uv run --frozen --all-packages ruff check .

format:
	uv run --frozen --all-packages ruff format .

format-check:
	uv run --frozen --all-packages ruff format --check .

lock-check:
	uv lock --check
	uv lock --directory backend/ops/mcp --check
	node frontend/web/scripts/check-lockfile.mjs

typecheck:
	uv run --frozen --all-packages mypy \
		backend/shared/src \
		backend/ops/common/src \
		backend/ops/api/src \
		backend/ops/outbox-publisher/src \
		backend/knowledge/common/src \
		backend/knowledge/api/src \
		backend/knowledge/index-worker/src \
		db/migrations/src \
		tools
	MYPYPATH=backend/ops/mcp/src uv run --frozen --all-packages mypy --python-executable backend/ops/mcp/.venv/bin/python backend/ops/mcp/src

test-unit:
	uv run --frozen --all-packages pytest \
		backend/shared/tests \
		backend/ops/common/tests \
		backend/ops/api/tests \
		backend/ops/outbox-publisher/tests \
		backend/knowledge/common/tests \
		backend/knowledge/api/tests \
		backend/knowledge/index-worker/tests \
		tests/unit
	uv run --directory backend/ops/mcp --frozen pytest

test-frontend:
	uv run --frozen --all-packages python -m tools.export_openapi --check
	npm --prefix frontend/web run check:api
	npm --prefix frontend/web run typecheck
	npm --prefix frontend/web run lint
	npm --prefix frontend/web run test

build-frontend:
	npm --prefix frontend/web run build

smoke-frontend:
	npm --prefix frontend/web run smoke

test-int:
	uv run --frozen --all-packages pytest tests/integration -m "not live_llm and not infra_chaos"

check: lint format-check typecheck test-unit test-frontend
