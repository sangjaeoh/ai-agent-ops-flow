from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ops_mcp.tools.external import (
    DEFAULT_NAGER_BASE_URL,
    is_valid_url,
    load_local_kr_holidays,
    parse_webhook_channels,
)

_PG_DSN_SCHEMES: tuple[str, ...] = ("postgresql", "postgres", "postgresql+psycopg")


class McpServerSettings(BaseSettings):
    """독립 FastMCP 서버 환경 설정. shared에 의존하지 않는다."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["local", "production"] = "local"
    log_level: str = "INFO"
    service_name: str = "ops-mcp"

    mcp_readonly_db_dsn: str = "postgresql://mcp_readonly:mcp_ro_pass@postgres:5432/ops_flow"
    mcp_db_pool_size: int = 2
    mcp_db_max_overflow: int = 2
    mcp_api_token: str = "dev-mcp-secret"  # noqa: S105 - 기본 개발용 MCP 토큰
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


def _is_valid_url(raw: str, *, allowed_schemes: tuple[str, ...]) -> bool:
    return is_valid_url(raw, allowed_schemes=allowed_schemes)


def _validate_webhook_channels(settings: McpServerSettings) -> None:
    webhook_channels = parse_webhook_channels(settings.webhook_channels_json)
    for channel_key, target_url in webhook_channels.items():
        if not target_url:
            continue
        if not _is_valid_url(target_url, allowed_schemes=("http", "https")):
            raise RuntimeError(
                f"Configured webhook URL for channel '{channel_key}' must be a valid http:// or https:// URL."
            )


def validate_mcp_settings(settings: McpServerSettings) -> None:
    if settings.mcp_db_pool_size < 1:
        raise RuntimeError("MCP_DB_POOL_SIZE must be at least 1.")
    if settings.mcp_db_max_overflow < 0:
        raise RuntimeError("MCP_DB_MAX_OVERFLOW must be non-negative.")
    # 예외 메시지에 원문 DSN(자격증명 포함 가능)이 노출되지 않도록 환경변수 이름만 사용한다.
    if not settings.mcp_readonly_db_dsn.strip():
        raise RuntimeError("MCP_READONLY_DB_DSN must not be blank.")
    if not _is_valid_url(settings.mcp_readonly_db_dsn, allowed_schemes=_PG_DSN_SCHEMES):
        schemes = ", ".join(_PG_DSN_SCHEMES)
        raise RuntimeError(f"MCP_READONLY_DB_DSN must be a valid URL with scheme ({schemes}).")
    token = settings.mcp_api_token.strip()
    if not token:
        raise RuntimeError("MCP_API_TOKEN must not be blank.")

    if not _is_valid_url(settings.nager_api_base_url, allowed_schemes=("http", "https")):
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
