"""공용 psycopg_pool 팩토리.

런타임에서는 LangGraph 체크포인터(ADR-5)만 사용하며, `create_ops_pool` · `create_knowledge_pool`은 통합 테스트 전용이다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from psycopg import AsyncConnection
from psycopg import Error as PsycopgError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

logger = logging.getLogger(__name__)

DEFAULT_POOL_TIMEOUT_SEC = 5.0
DEFAULT_POOL_MAX_LIFETIME_SEC = 1800.0
DEFAULT_POOL_MAX_IDLE_SEC = 300.0


async def _configure_vector(conn: AsyncConnection[Any]) -> None:
    # pgvector는 knowledge 풀 커넥션에서만 필요하므로 지연 임포트해 의존성을 격리한다.
    from pgvector.psycopg import register_vector_async

    await register_vector_async(conn)


def create_ops_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 6,
    timeout: float = DEFAULT_POOL_TIMEOUT_SEC,
) -> AsyncConnectionPool[Any]:
    # 통합 테스트 전용 풀. 런타임 ops 서비스는 SQLAlchemy Async 엔진을 사용한다.
    return AsyncConnectionPool(
        conninfo=dsn,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        max_lifetime=DEFAULT_POOL_MAX_LIFETIME_SEC,
        max_idle=DEFAULT_POOL_MAX_IDLE_SEC,
        check=AsyncConnectionPool.check_connection,
        open=False,
        kwargs={
            # PgBouncer Transaction Pooling 호환을 위해 prepared statement를 비활성화한다.
            "prepare_threshold": None,
        },
    )


def create_langgraph_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 8,
    timeout: float = DEFAULT_POOL_TIMEOUT_SEC,
) -> AsyncConnectionPool[Any]:
    return AsyncConnectionPool(
        conninfo=dsn,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        max_lifetime=DEFAULT_POOL_MAX_LIFETIME_SEC,
        max_idle=DEFAULT_POOL_MAX_IDLE_SEC,
        check=AsyncConnectionPool.check_connection,
        open=False,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": None,
        },
    )


def create_knowledge_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 6,
    timeout: float = DEFAULT_POOL_TIMEOUT_SEC,
) -> AsyncConnectionPool[Any]:
    # 통합 테스트 전용 풀. 런타임 knowledge 서비스(rag-worker·retrieval-service)는 SQLAlchemy Async 엔진을 사용한다.
    return AsyncConnectionPool(
        conninfo=dsn,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        max_lifetime=DEFAULT_POOL_MAX_LIFETIME_SEC,
        max_idle=DEFAULT_POOL_MAX_IDLE_SEC,
        check=AsyncConnectionPool.check_connection,
        open=False,
        configure=_configure_vector,
        kwargs={
            "prepare_threshold": None,
        },
    )


async def check_db_health(pool: AsyncConnectionPool[Any] | None, *, timeout_sec: float = 3.0) -> bool:
    if pool is None:
        return False

    async def _ping() -> bool:
        async with pool.connection(timeout=timeout_sec) as conn, conn.cursor() as cur:
            await cur.execute("SELECT 1 AS ok")
            row = await cur.fetchone()
            if row is None:
                return False
            if isinstance(row, Mapping):
                return bool(row.get("ok") == 1)
            return bool(row[0] == 1)

    try:
        return await asyncio.wait_for(_ping(), timeout=timeout_sec)
    except TimeoutError:
        logger.warning(
            "DB 헬스체크 타임아웃 (%.1f초 초과)",
            timeout_sec,
            extra={"event": "db_healthcheck_timeout"},
        )
        return False
    except (PsycopgError, PoolTimeout, OSError) as exc:
        logger.warning("DB 헬스체크 실패: %s", exc, extra={"event": "db_healthcheck_failed"})
        return False
