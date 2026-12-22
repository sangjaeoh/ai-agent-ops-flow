from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KST = timezone(timedelta(hours=9))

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
    """현재 한국 표준시(KST, UTC+9) 시각을 반환한다."""
    return datetime.now(tz=KST)


def today_kst() -> date:
    """현재 한국 표준시(KST, UTC+9) 기준 날짜를 반환한다."""
    return now_kst().date()


class BaseServiceSettings(BaseSettings):
    """`app/` 하위 서비스가 공통으로 상속하는 환경 설정.

    주의: 이 모듈은 `retrieval-service`와 `outbox-relay`도 임포트하므로
    `sqlalchemy`, `alembic`, `fastapi`, `langgraph` 등 무거운 의존성을 임포트하면 안 된다.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["local", "production"] = "local"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    service_name: str = "api"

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
        """전 환경(local/production) 공통 구조적 파라미터 경계를 검증한다."""

    def validate_production_startup(self) -> None:
        """`APP_ENV=production` 전용 시크릿·DSN·보안 가드를 Fail-Closed로 검증한다."""

    def validate_startup(self) -> None:
        """서비스 기동 시 공통 경계 및 운영 Fail-Closed 설정을 검증한다."""
        self.validate_common_startup()
        if self.is_production:
            self.validate_production_startup()


def validate_http_url(name: str, value: str) -> None:
    """HTTP/HTTPS 엔드포인트 URL이 비어 있지 않고 유효한 스킴·호스트를 갖는지 검증한다."""
    stripped = value.strip()
    if not stripped:
        raise RuntimeError(f"{name} must not be blank.")
    parsed = urlparse(stripped)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError(f"{name} must be a valid http:// or https:// URL.")


def validate_production_secret(name: str, value: str) -> None:
    """운영 환경에서 비어 있거나 `dev-` 접두사가 붙은 시크릿을 거부한다."""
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
    """운영 환경 DSN/브로커 URL의 스킴·호스트·비밀번호를 검증한다(예외에 원문 DSN 미포함)."""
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
    """운영 환경 Redis URL의 유효성과 인증·TLS·취약 비밀번호 여부를 검증한다."""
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
