from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.common.models import SourceDocument
from app.shared.contracts.enums import SyncStatus
from app.shared.contracts.retrieval import SyncStatusFilter

DEFAULT_DB_STATEMENT_TIMEOUT_MS = 3000

_SET_SYNC_READ_ISOLATION_SQL = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
_SET_STATEMENT_TIMEOUT_STMT = select(func.set_config("statement_timeout", bindparam("timeout_ms"), True))
_ISSUE_SYNC_STATUSES: tuple[str, ...] = (str(SyncStatus.FAILED), str(SyncStatus.DEAD_LETTER))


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
    status_filter: SyncStatusFilter = "all",
    page: int = 1,
    size: int = 20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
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

    worker_map = {str(row["last_attempt_status"]): int(row["cnt"]) for row in worker_count_rows}
    if status_filter == "issues":
        total_items = worker_map.get(SyncStatus.FAILED, 0) + worker_map.get(SyncStatus.DEAD_LETTER, 0)
    else:
        total_items = sum(worker_map.values())

    offset = max(0, (page - 1) * size)
    if total_items == 0 or offset >= total_items:
        return worker_count_rows, serving_count_rows, [], total_items

    # WHY: raw_body TOAST 읽기를 차단하기 위해 명시 컬럼만 조회하고, 부분 인덱스 매칭을 위해 IS NOT NULL 조건을 항상 유지한다.
    stmt = select(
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
    ).where(SourceDocument.last_attempt_status.is_not(None))

    if status_filter == "issues":
        stmt = stmt.where(SourceDocument.last_attempt_status.in_(_ISSUE_SYNC_STATUSES))

    recent_rows = [
        dict(row)
        for row in (
            await session.execute(
                stmt.order_by(
                    SourceDocument.updated_at.desc(),
                    SourceDocument.source_type.asc(),
                    SourceDocument.source_key.asc(),
                )
                .offset(offset)
                .limit(size)
            )
        )
        .mappings()
        .all()
    ]
    return worker_count_rows, serving_count_rows, recent_rows, total_items
