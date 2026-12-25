from __future__ import annotations

import math
from collections.abc import Collection
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KST = timezone(timedelta(hours=9))
PG_DSN_SCHEMES: tuple[str, ...] = ("postgresql", "postgres", "postgresql+psycopg")
AMQP_DSN_SCHEMES: tuple[str, ...] = ("amqp", "amqps")

DEFAULT_LOCAL_DSN_PASSWORDS: frozenset[str] = frozenset(
    {
        "postgres",
        "ops_rw_pass",
        "knowledge_rw_pass",
        "mcp_ro_pass",
        "ops_flow_pass",
    }
)
DEFAULT_LOCAL_REDIS_LOCK_URL = "redis://redis:6379/0"


def now_kst() -> datetime:
    return datetime.now(tz=KST)


def today_kst() -> date:
    return now_kst().date()


class BaseServiceSettings(BaseSettings):
    """워크스페이스 백엔드 서비스 공통 설정.

    knowledge-api와 outbox-publisher도 임포트하므로 sqlalchemy, fastapi, langgraph 같은 무거운 의존성은 여기서 임포트하지 않는다.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["local", "production"] = "local"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    service_name: str = "ops-api"

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def validate_common_startup(self) -> None:
        pass

    def validate_production_startup(self) -> None:
        pass

    def validate_startup(self) -> None:
        self.validate_common_startup()
        if self.is_production:
            self.validate_production_startup()


def require_positive_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0.0:
        raise RuntimeError(f"{name} must be a positive finite number.")


def require_non_negative_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value < 0.0:
        raise RuntimeError(f"{name} must be a non-negative finite number.")


def validate_http_url(name: str, value: str) -> None:
    stripped = value.strip()
    if not stripped:
        raise RuntimeError(f"{name} must not be blank.")
    parsed = urlparse(stripped)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError(f"{name} must be a valid http:// or https:// URL.")


def validate_production_secret(name: str, value: str) -> None:
    stripped = value.strip()
    if not stripped or stripped.lower().startswith("dev-"):
        raise RuntimeError(
            f"APP_ENV=production forbids blank or 'dev-' prefixed {name}. Configure a strong production secret."
        )


def validate_production_dsn(
    name: str,
    url: str,
    *,
    allowed_schemes: Collection[str],
    forbidden_passwords: Collection[str] = DEFAULT_LOCAL_DSN_PASSWORDS,
) -> None:
    # 예외 메시지에 원문 DSN이 노출되지 않도록 환경변수 이름만 사용한다.
    stripped = url.strip()
    if not stripped:
        raise RuntimeError(f"APP_ENV=production requires a non-blank {name}.")

    parsed = urlparse(stripped)
    if parsed.scheme not in allowed_schemes or not parsed.hostname:
        raise RuntimeError(f"{name} is not a valid connection URL for production.")

    raw_password = parsed.password
    if raw_password is None:
        raise RuntimeError(f"APP_ENV=production requires a strong password in {name}.")
    decoded_password = unquote(raw_password).strip()
    if not decoded_password or decoded_password.lower().startswith("dev-") or decoded_password in forbidden_passwords:
        raise RuntimeError(
            f"APP_ENV=production forbids blank, default, or 'dev-' prefixed password in {name}. "
            "Configure a strong production credential."
        )


def validate_production_redis_url(
    name: str,
    url: str,
    *,
    forbidden_passwords: Collection[str] = DEFAULT_LOCAL_DSN_PASSWORDS,
) -> None:
    stripped = url.strip()
    if not stripped:
        raise RuntimeError(f"APP_ENV=production requires a non-blank {name}.")

    parsed = urlparse(stripped)
    if parsed.scheme not in ("redis", "rediss") or not parsed.hostname:
        raise RuntimeError(f"{name} must be a valid redis:// or rediss:// URL.")

    normalized_no_slash = stripped.rstrip("/")
    if normalized_no_slash == DEFAULT_LOCAL_REDIS_LOCK_URL:
        raise RuntimeError(
            f"APP_ENV=production forbids the default unauthenticated local URL in {name}. "
            "Configure an authenticated or TLS-protected production Redis URL."
        )

    if parsed.password is None and parsed.scheme != "rediss":
        raise RuntimeError(
            f"APP_ENV=production forbids unauthenticated plaintext redis:// URL in {name}. "
            "Configure a strong password or use rediss://."
        )

    if parsed.password is not None:
        decoded_password = unquote(parsed.password).strip()
        if (
            not decoded_password
            or decoded_password.lower().startswith("dev-")
            or decoded_password in forbidden_passwords
        ):
            raise RuntimeError(
                f"APP_ENV=production forbids blank, default, or 'dev-' prefixed password in {name}. "
                "Configure a strong production credential."
            )
