from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.dependencies import get_http_headers
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine

from mcp_server.database import create_mcp_engine, probe_mcp_engine_startup
from mcp_server.log_config import configure_mcp_logging, trace_id_var
from mcp_server.tool_registry import (
    make_traced_tool_decorator,
    register_health_routes,
    register_mcp_tools,
)
from mcp_server.tools.external_tools import (
    DEFAULT_NAGER_BASE_URL,
    LOCAL_HOLIDAYS_PATH,
    format_verified_years_span,
    load_local_kr_holidays,
    parse_webhook_channels,
)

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


_DEFAULT_LOCAL_DB_PASSWORDS: frozenset[str] = frozenset(
    {
        "postgres",
        "ops_rw_pass",
        "knowledge_rw_pass",
        "mcp_ro_pass",
        "ops_flow_pass",
    }
)


class McpServerSettings(BaseSettings):
    """독립 FastMCP 서버 전용 환경 설정(`app/shared` 비의존)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["local", "production"] = "local"
    log_level: str = "INFO"
    service_name: str = "mcp-server"

    mcp_readonly_db_dsn: str = "postgresql://mcp_readonly:mcp_ro_pass@postgres:5432/ops_flow"
    mcp_db_pool_size: int = 2
    mcp_db_max_overflow: int = 2
    mcp_api_token: str = "dev-mcp-secret"  # noqa: S105 - local-dev default; rejected in production
    webhook_channels_json: str = '{"general_affairs":"","ops_alert":""}'
    nager_api_base_url: str = DEFAULT_NAGER_BASE_URL
    local_holidays_path: str = ""

    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8001

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


def _validate_mcp_production_dsn(dsn: str) -> None:
    stripped = dsn.strip()
    if not stripped:
        raise RuntimeError("APP_ENV=production requires a non-blank MCP_READONLY_DB_DSN.")
    parsed = urlparse(stripped)
    if parsed.scheme not in ("postgresql", "postgres", "postgresql+psycopg") or not parsed.hostname:
        raise RuntimeError("MCP_READONLY_DB_DSN is not a valid connection URL for production.")
    if parsed.password is None:
        raise RuntimeError("APP_ENV=production requires a strong password in MCP_READONLY_DB_DSN.")
    decoded = unquote(parsed.password).strip()
    if not decoded or decoded.lower().startswith("dev-") or decoded in _DEFAULT_LOCAL_DB_PASSWORDS:
        raise RuntimeError(
            "APP_ENV=production forbids blank, default, or 'dev-' prefixed password in MCP_READONLY_DB_DSN."
        )


def _validate_webhook_channels(settings: McpServerSettings) -> None:
    webhook_channels = parse_webhook_channels(settings.webhook_channels_json)
    for channel_key, target_url in webhook_channels.items():
        if not target_url:
            if settings.is_production:
                raise RuntimeError(
                    f"APP_ENV=production forbids blank webhook URL (mock mode) for channel '{channel_key}'."
                )
            continue
        parsed_url = urlparse(target_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise RuntimeError(
                f"Configured webhook URL for channel '{channel_key}' must be a valid http:// or https:// URL."
            )
        if settings.is_production and parsed_url.scheme != "https":
            raise RuntimeError(f"APP_ENV=production requires https:// webhook URL for channel '{channel_key}'.")


def validate_mcp_settings(settings: McpServerSettings) -> None:
    """기동 시 `MCP_API_TOKEN`, 풀 크기, 외부 URL, Webhook 허용 채널, 운영 DB DSN을 Fail-Closed로 검증한다."""
    if settings.mcp_db_pool_size < 1:
        raise RuntimeError("MCP_DB_POOL_SIZE must be at least 1.")
    if settings.mcp_db_max_overflow < 0:
        raise RuntimeError("MCP_DB_MAX_OVERFLOW must be non-negative.")
    token = settings.mcp_api_token.strip()
    if not token:
        raise RuntimeError("MCP_API_TOKEN must not be blank.")
    if settings.is_production and token.lower().startswith("dev-"):
        raise RuntimeError("APP_ENV=production forbids blank or 'dev-' prefixed secret for MCP_API_TOKEN.")

    nager_parsed = urlparse(settings.nager_api_base_url.strip())
    if nager_parsed.scheme not in ("http", "https") or not nager_parsed.netloc:
        raise RuntimeError("NAGER_API_BASE_URL must be a valid http:// or https:// URL.")

    holidays_path_raw = settings.local_holidays_path.strip()
    if holidays_path_raw:
        holidays_path = Path(holidays_path_raw)
        if not holidays_path.is_file():
            raise RuntimeError(f"LOCAL_HOLIDAYS_PATH does not exist: {holidays_path}")
        try:
            load_local_kr_holidays(holidays_path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"LOCAL_HOLIDAYS_PATH failed to load: {exc}") from exc

    _validate_webhook_channels(settings)

    if settings.is_production:
        _validate_mcp_production_dsn(settings.mcp_readonly_db_dsn)


def _bind_request_trace_id() -> tuple[str | None, Any]:
    headers = get_http_headers()
    raw = (headers.get("x-trace-id") or "").strip()
    normalized = raw.lower() if raw and _HEX_32_RE.fullmatch(raw) else None
    token = trace_id_var.set(normalized)
    return normalized, token


def _build_mcp_lifespan(cfg: McpServerSettings, runtime: McpRuntime, logger: logging.Logger) -> Any:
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


def create_mcp_server(settings: McpServerSettings | None = None) -> FastMCP:
    """StaticTokenVerifier 인증과 5개 도구를 등록한 독립 FastMCP 서버를 생성한다."""
    cfg = settings or McpServerSettings()
    validate_mcp_settings(cfg)
    webhook_channels = parse_webhook_channels(cfg.webhook_channels_json)
    holidays_path = Path(cfg.local_holidays_path.strip()) if cfg.local_holidays_path.strip() else LOCAL_HOLIDAYS_PATH
    holidays_span = format_verified_years_span(load_local_kr_holidays(holidays_path).keys())

    runtime = McpRuntime()
    logger = logging.getLogger("mcp_server.server")
    auth = StaticTokenVerifier(
        tokens={
            cfg.mcp_api_token.strip(): {
                "client_id": "ops-api",
                "scopes": ["tools"],
            }
        }
    )

    mcp = FastMCP(
        name="ai-agent-ops-mcp",
        auth=auth,
        lifespan=_build_mcp_lifespan(cfg, runtime, logger),
    )

    register_health_routes(mcp, runtime)
    register_mcp_tools(
        mcp,
        runtime=runtime,
        cfg=cfg,
        webhook_channels=webhook_channels,
        holidays_path=holidays_path,
        holidays_span=holidays_span,
        traced_tool=make_traced_tool_decorator(logger, _bind_request_trace_id),
    )
    return mcp


def main() -> None:
    settings = McpServerSettings()
    configure_mcp_logging(settings.service_name, settings.log_level)
    mcp = create_mcp_server(settings)
    mcp.run(
        transport="http",
        host=settings.mcp_host,
        port=settings.mcp_port,
        stateless_http=True,
        show_banner=False,
        uvicorn_config={"log_config": None, "timeout_graceful_shutdown": 10},
    )


if __name__ == "__main__":
    main()
