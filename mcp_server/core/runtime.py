from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from sqlalchemy.ext.asyncio import AsyncEngine

from mcp_server.core.config import McpServerSettings
from mcp_server.core.database import create_mcp_engine, probe_mcp_engine_startup
from mcp_server.core.logging import trace_id_var

_HEX_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


@dataclass(slots=True)
class McpRuntime:
    """독립 FastMCP 서버의 DB 엔진과 공유 HTTP 클라이언트 수명주기 상태."""

    engine: AsyncEngine | None = None
    http_client: httpx.AsyncClient | None = None

    def require_engine(self) -> AsyncEngine:
        if self.engine is None:
            raise RuntimeError("MCP database engine is not initialized.")
        return self.engine


def bind_request_trace_id() -> tuple[str | None, Any]:
    headers = get_http_headers()
    raw = (headers.get("x-trace-id") or "").strip()
    normalized = raw.lower() if raw and _HEX_32_RE.fullmatch(raw) else None
    token = trace_id_var.set(normalized)
    return normalized, token


def build_mcp_lifespan(cfg: McpServerSettings, runtime: McpRuntime, logger: logging.Logger) -> Any:
    @asynccontextmanager
    async def mcp_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        engine = create_mcp_engine(
            cfg.mcp_readonly_db_dsn,
            pool_size=cfg.mcp_db_pool_size,
            max_overflow=cfg.mcp_db_max_overflow,
        )
        http_client = httpx.AsyncClient(
            follow_redirects=False,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        try:
            await probe_mcp_engine_startup(engine, timeout_sec=5.0)
            runtime.engine = engine
            runtime.http_client = http_client
            logger.info(
                "mcp_engine 초기화 완료 (pool_size=%d, max_overflow=%d, prepare_threshold=None)",
                cfg.mcp_db_pool_size,
                cfg.mcp_db_max_overflow,
                extra={"event": "mcp_engine_opened"},
            )
            yield {"engine": engine, "http_client": http_client}
        finally:
            runtime.engine = None
            runtime.http_client = None
            with suppress(Exception):
                await http_client.aclose()
            with suppress(Exception):
                await engine.dispose()
            logger.info("mcp_engine 종료 완료", extra={"event": "mcp_engine_closed"})

    return mcp_lifespan
