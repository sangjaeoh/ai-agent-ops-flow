from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mcp_server.tools.external import (
    DEFAULT_NAGER_BASE_URL,
    load_local_kr_holidays,
    parse_webhook_channels,
)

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
