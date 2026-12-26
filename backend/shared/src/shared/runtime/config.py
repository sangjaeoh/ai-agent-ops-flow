from __future__ import annotations

import ipaddress
import math
import re
import unicodedata
from collections.abc import Collection
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KST = timezone(timedelta(hours=9))
PG_DSN_SCHEMES: tuple[str, ...] = ("postgresql", "postgres", "postgresql+psycopg")
AMQP_DSN_SCHEMES: tuple[str, ...] = ("amqp", "amqps")
REDIS_DSN_SCHEMES: tuple[str, ...] = ("redis", "rediss")
_IPV4_STYLE_HOST_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$")


def now_kst() -> datetime:
    return datetime.now(tz=KST)


def today_kst() -> date:
    return now_kst().date()


class BaseServiceSettings(BaseSettings):
    """워크스페이스 백엔드 서비스 공통 설정.

    워커와 마이그레이션도 공유하므로 fastapi, langgraph, aio_pika, kiwipiepy 같은 도메인·프로세스 전용 의존성은 임포트하지 않는다.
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

    def validate_startup(self) -> None:
        pass


def require_positive_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0.0:
        raise RuntimeError(f"{name} must be a positive finite number.")


def require_non_negative_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value < 0.0:
        raise RuntimeError(f"{name} must be a non-negative finite number.")


def _is_valid_ip_literal(hostport: str, hostname: str) -> bool:
    if hostport.startswith("["):
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
    elif _IPV4_STYLE_HOST_RE.match(hostname):
        try:
            ipaddress.IPv4Address(hostname)
        except ValueError:
            return False
    return True


def _is_valid_url_with_schemes(raw: str, *, allowed_schemes: Collection[str]) -> bool:
    if not raw or "#" in raw or any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf") for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in allowed_schemes or not raw.startswith(f"{parsed.scheme}://") or not hostname:
        return False
    if parsed.netloc.count("@") > 1 or "\\" in parsed.netloc:
        return False
    hostport = parsed.netloc.rpartition("@")[2]
    if hostport.endswith(":") or not _is_valid_ip_literal(hostport, hostname):
        return False
    return port is None or 1 <= port <= 65535


def to_psycopg_dsn(dsn: str) -> str:
    """SQLAlchemy용 `postgresql+psycopg://` 접두사를 순수 `psycopg` 연결용 `postgresql://`로 정규화한다."""
    stripped = dsn.strip()
    if not stripped:
        raise ValueError("Database DSN must not be blank.")
    if stripped.startswith("postgresql+psycopg://"):
        return "postgresql://" + stripped[len("postgresql+psycopg://") :]
    if stripped.startswith(("postgresql://", "postgres://")):
        return stripped
    raise ValueError(
        "Unsupported PostgreSQL DSN scheme (expected postgres://, postgresql://, or postgresql+psycopg://)."
    )


def validate_http_url(name: str, value: str) -> None:
    if not value.strip():
        raise RuntimeError(f"{name} must not be blank.")
    if not _is_valid_url_with_schemes(value, allowed_schemes=("http", "https")):
        raise RuntimeError(f"{name} must be a valid http:// or https:// URL.")


def validate_connection_url(
    name: str,
    url: str,
    *,
    allowed_schemes: Collection[str],
) -> None:
    # 예외 메시지에 원문 DSN(자격증명 포함 가능)이 노출되지 않도록 환경변수 이름만 사용한다.
    if not url.strip():
        raise RuntimeError(f"{name} must not be blank.")
    if not _is_valid_url_with_schemes(url, allowed_schemes=allowed_schemes):
        schemes = ", ".join(allowed_schemes)
        raise RuntimeError(f"{name} must be a valid URL with scheme ({schemes}).")
