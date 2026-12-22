"""`retrieval-service`, LangGraph, 통합 테스트에서 쓰는 공용 `psycopg_pool` 팩토리.

주의: 이 모듈에서는 `sqlalchemy`를 임포트하면 안 된다.
`retrieval-service`가 이 모듈을 사용하며 768m 메모리 한도를 위해 `sqlalchemy` 의존성을 배제한다.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from psycopg import AsyncConnection
from psycopg import Error as PsycopgError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

logger = logging.getLogger(__name__)

DEFAULT_POOL_TIMEOUT_SEC = 5.0
DEFAULT_POOL_MAX_LIFETIME_SEC = 1800.0
DEFAULT_POOL_MAX_IDLE_SEC = 300.0


async def _configure_vector(conn: AsyncConnection) -> None:
    from pgvector.psycopg import register_vector_async

    await register_vector_async(conn)


def create_ops_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 6,
    timeout: float = DEFAULT_POOL_TIMEOUT_SEC,
) -> AsyncConnectionPool:
    """통합 테스트 전용 `ops_api_rw` `psycopg_pool` 헬퍼.

    런타임 `ops` 서비스(`api`, `outbox-relay`)는 `app/shared/db/sqlalchemy.py`의 SQLAlchemy 2.0 Async 엔진을 사용한다.
    """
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
            "prepare_threshold": None,
        },
    )


def create_langgraph_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 8,
    timeout: float = DEFAULT_POOL_TIMEOUT_SEC,
) -> AsyncConnectionPool:
    """LangGraph Saver·Store용 PgBouncer 호환 autocommit/dict_row 풀을 생성한다."""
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
) -> AsyncConnectionPool:
    """`retrieval-service`용 PgBouncer 호환 `knowledge_rw` 풀을 생성한다."""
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


async def check_db_health(pool: AsyncConnectionPool | None, *, timeout_sec: float = 3.0) -> bool:
    """tuple_row와 dict_row 커넥션 모두에서 풀 연결 상태를 안전하게 확인한다."""
    if pool is None:
        return False
    try:
        async with pool.connection(timeout=timeout_sec) as conn, conn.cursor() as cur:
            await cur.execute("SELECT 1 AS ok")
            row = await cur.fetchone()
            if row is None:
                return False
            if isinstance(row, Mapping):
                return row.get("ok") == 1
            return row[0] == 1
    except (PsycopgError, PoolTimeout, OSError, TimeoutError) as exc:
        logger.warning("DB 헬스체크 실패: %s", exc)
        return False
