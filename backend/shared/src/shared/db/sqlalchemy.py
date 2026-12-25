"""공용 SQLAlchemy 2.0 Async 엔진 유틸리티.

LangGraph 체크포인터(ADR-5)를 제외한 전 워크스페이스 백엔드 서비스(`ops-api`, `outbox-publisher`, `index-worker`, `knowledge-api`)가 공용한다.
"""

from __future__ import annotations

import asyncio
import logging

from psycopg import Error as PsycopgError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger(__name__)

DEFAULT_POOL_TIMEOUT_SEC = 5.0
DEFAULT_POOL_RECYCLE_SEC = 1800
DEFAULT_QUERY_CACHE_SIZE = 200
DEFAULT_CONNECT_TIMEOUT_SEC = 5


def to_sqlalchemy_psycopg_dsn(dsn: str) -> str:
    stripped = dsn.strip()
    if not stripped:
        raise ValueError("Database DSN must not be blank.")
    if stripped.startswith("postgresql+psycopg://"):
        return stripped
    if stripped.startswith("postgresql://"):
        return "postgresql+psycopg://" + stripped[len("postgresql://") :]
    if stripped.startswith("postgres://"):
        return "postgresql+psycopg://" + stripped[len("postgres://") :]
    raise ValueError(
        "Unsupported PostgreSQL DSN scheme (expected postgres://, postgresql://, or postgresql+psycopg://)."
    )


def create_async_pg_engine(
    dsn: str,
    *,
    pool_size: int,
    max_overflow: int,
    pool_timeout: float = DEFAULT_POOL_TIMEOUT_SEC,
    pool_recycle: int = DEFAULT_POOL_RECYCLE_SEC,
    pool_pre_ping: bool = True,
    pool_use_lifo: bool = True,
    query_cache_size: int = DEFAULT_QUERY_CACHE_SIZE,
) -> AsyncEngine:
    return create_async_engine(
        to_sqlalchemy_psycopg_dsn(dsn),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
        pool_pre_ping=pool_pre_ping,
        pool_use_lifo=pool_use_lifo,
        query_cache_size=query_cache_size,
        connect_args={
            # PgBouncer Transaction Pooling 호환을 위해 prepared statement를 비활성화한다.
            "prepare_threshold": None,
            "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SEC,
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def probe_engine_startup(engine: AsyncEngine, *, timeout_sec: float = 5.0) -> None:
    async def _probe() -> None:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            if result.scalar() != 1:
                raise RuntimeError("Unexpected result from startup SELECT 1 probe.")

    await asyncio.wait_for(_probe(), timeout=timeout_sec)


async def check_engine_health(
    engine: AsyncEngine | None,
    *,
    timeout_sec: float = 3.0,
) -> tuple[bool, str | None]:
    if engine is None:
        return False, "engine_not_initialized"

    async def _ping() -> bool:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            return result.scalar() == 1

    try:
        ok = await asyncio.wait_for(_ping(), timeout=timeout_sec)
    except TimeoutError:
        logger.warning(
            "SQLAlchemy 엔진 헬스체크 타임아웃 (%.1f초 초과)",
            timeout_sec,
            extra={"event": "db_healthcheck_timeout"},
        )
        return False, "database_timeout"
    except (SQLAlchemyError, PsycopgError, OSError) as exc:
        logger.warning(
            "SQLAlchemy 엔진 헬스체크 실패 (%s): %s",
            type(exc).__name__,
            exc,
            extra={"event": "db_healthcheck_failed"},
        )
        return False, "database_unavailable"

    if not ok:
        return False, "unexpected_health_response"
    return True, None
