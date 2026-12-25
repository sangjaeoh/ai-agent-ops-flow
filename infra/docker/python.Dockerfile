# syntax=docker/dockerfile:1.7

FROM python:3.12.10-slim-bookworm AS base
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# WHY: 워크스페이스 메타데이터만 먼저 복사해 외부 의존성 레이어를 캐싱한다.
FROM base AS workspace-meta
COPY pyproject.toml uv.lock ./
COPY backend/shared/pyproject.toml ./backend/shared/
COPY backend/ops/common/pyproject.toml ./backend/ops/common/
COPY backend/ops/api/pyproject.toml ./backend/ops/api/
COPY backend/ops/outbox-publisher/pyproject.toml ./backend/ops/outbox-publisher/
COPY backend/knowledge/common/pyproject.toml ./backend/knowledge/common/
COPY backend/knowledge/api/pyproject.toml ./backend/knowledge/api/
COPY backend/knowledge/index-worker/pyproject.toml ./backend/knowledge/index-worker/
COPY db/migrations/pyproject.toml ./db/migrations/

# 공통 비루트 런타임 베이스
FROM python:3.12.10-slim-bookworm AS runtime-base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

# --- Target 1: ops-api ---
FROM workspace-meta AS build-ops-api
RUN uv sync --frozen --package ops-api --no-install-workspace --no-dev
COPY backend/shared/src ./backend/shared/src
COPY backend/ops/common/src ./backend/ops/common/src
COPY backend/ops/api/src ./backend/ops/api/src
RUN uv sync --frozen --package ops-api --no-editable --no-dev

FROM runtime-base AS ops-api
COPY --from=build-ops-api --chown=appuser:appuser /app/.venv /app/.venv
USER appuser
EXPOSE 8000
CMD ["python", "-m", "ops_api.server"]

# --- Target 2: outbox-publisher ---
FROM workspace-meta AS build-outbox-publisher
RUN uv sync --frozen --package ops-outbox-publisher --no-install-workspace --no-dev
COPY backend/shared/src ./backend/shared/src
COPY backend/ops/common/src ./backend/ops/common/src
COPY backend/ops/outbox-publisher/src ./backend/ops/outbox-publisher/src
RUN uv sync --frozen --package ops-outbox-publisher --no-editable --no-dev

FROM runtime-base AS outbox-publisher
COPY --from=build-outbox-publisher --chown=appuser:appuser /app/.venv /app/.venv
USER appuser
CMD ["python", "-m", "ops_outbox_publisher.main"]

# --- Target 3: knowledge-api ---
FROM workspace-meta AS build-knowledge-api
RUN uv sync --frozen --package knowledge-api --no-install-workspace --no-dev
COPY backend/shared/src ./backend/shared/src
COPY backend/knowledge/common/src ./backend/knowledge/common/src
COPY backend/knowledge/api/src ./backend/knowledge/api/src
RUN uv sync --frozen --package knowledge-api --no-editable --no-dev

FROM runtime-base AS knowledge-api
COPY --from=build-knowledge-api --chown=appuser:appuser /app/.venv /app/.venv
USER appuser
EXPOSE 8002
CMD ["python", "-m", "knowledge_api.main"]

# --- Target 4: index-worker ---
FROM workspace-meta AS build-index-worker
RUN uv sync --frozen --package knowledge-index-worker --no-install-workspace --no-dev
COPY backend/shared/src ./backend/shared/src
COPY backend/knowledge/common/src ./backend/knowledge/common/src
COPY backend/knowledge/index-worker/src ./backend/knowledge/index-worker/src
RUN uv sync --frozen --package knowledge-index-worker --no-editable --no-dev

FROM runtime-base AS index-worker
COPY --from=build-index-worker --chown=appuser:appuser /app/.venv /app/.venv
USER appuser
CMD ["python", "-m", "knowledge_index_worker.main"]

# --- Target 5: db-migrations ---
FROM workspace-meta AS build-db-migrations
RUN uv sync --frozen --package db-migrations --no-install-workspace --no-dev
COPY backend/shared/src ./backend/shared/src
COPY backend/ops/common/src ./backend/ops/common/src
COPY db/migrations/src ./db/migrations/src
RUN uv sync --frozen --package db-migrations --no-editable --no-dev

FROM runtime-base AS db-migrations
COPY --from=build-db-migrations --chown=appuser:appuser /app/.venv /app/.venv
COPY --chown=appuser:appuser db/migrations/alembic.ini ./alembic.ini
USER appuser
CMD ["python", "-m", "db_migrations.runner"]
