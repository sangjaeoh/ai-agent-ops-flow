from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.common.models import SourceDocument

DEFAULT_DB_STATEMENT_TIMEOUT_MS = 3000

_SET_SYNC_READ_ISOLATION_SQL = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
_SET_STATEMENT_TIMEOUT_STMT = select(func.set_config("statement_timeout", bindparam("timeout_ms"), True))


async def configure_sync_read_transaction(
    session: AsyncSession,
    *,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> None:
    timeout_ms = max(1, int(statement_timeout_ms))
    await session.execute(_SET_SYNC_READ_ISOLATION_SQL)
    await session.execute(_SET_STATEMENT_TIMEOUT_STMT, {"timeout_ms": f"{timeout_ms}ms"})


async def fetch_sync_status_snapshot(
    session: AsyncSession,
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    worker_count_rows = [
        dict(row)
        for row in (
            await session.execute(
                select(
                    SourceDocument.last_attempt_status,
                    func.count().label("cnt"),
                )
                .where(SourceDocument.last_attempt_status.is_not(None))
                .group_by(SourceDocument.last_attempt_status)
            )
        )
        .mappings()
        .all()
    ]

    serving_count_rows = [
        dict(row)
        for row in (
            await session.execute(
                select(
                    SourceDocument.serving_status,
                    func.count().label("cnt"),
                ).group_by(SourceDocument.serving_status)
            )
        )
        .mappings()
        .all()
    ]

    # WHY: raw_body TOAST 읽기를 차단하기 위해 명시 컬럼만 조회한다.
    recent_rows = [
        dict(row)
        for row in (
            await session.execute(
                select(
                    SourceDocument.source_type,
                    SourceDocument.source_key,
                    SourceDocument.title,
                    SourceDocument.serving_status,
                    SourceDocument.serving_version,
                    SourceDocument.serving_op_rank,
                    SourceDocument.last_attempt_version,
                    SourceDocument.last_attempt_op_rank,
                    SourceDocument.last_attempt_status,
                    SourceDocument.last_error_code,
                    SourceDocument.retry_count,
                    SourceDocument.updated_at,
                )
                .where(SourceDocument.last_attempt_status.is_not(None))
                .order_by(
                    SourceDocument.updated_at.desc(),
                    SourceDocument.source_type.asc(),
                    SourceDocument.source_key.asc(),
                )
                .limit(limit)
            )
        )
        .mappings()
        .all()
    ]
    return worker_count_rows, serving_count_rows, recent_rows
