from __future__ import annotations

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.shared.contracts.enums import SyncErrorCode, SyncStatus
from app.shared.contracts.retrieval import (
    KnowledgeSyncStatusResponse,
    SourceSyncStateSummary,
    WorkerSyncCounts,
)


def _sanitize_error_code(raw: str | None) -> SyncErrorCode | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return SyncErrorCode(cleaned)
    except ValueError:
        return SyncErrorCode.WORKER_ERROR


async def get_knowledge_sync_status(
    pool: AsyncConnectionPool,
    *,
    limit: int = 20,
) -> KnowledgeSyncStatusResponse:
    """`knowledge.source_sync_state` 상태별 건수와 최근 갱신 목록을 집계한다(오류는 표준 코드만 노출)."""
    capped_limit = max(1, min(100, limit))
    async with pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SET LOCAL statement_timeout = '3s'")
        await cur.execute(
            """
            SELECT last_status, COUNT(*)::int AS cnt
            FROM knowledge.source_sync_state
            GROUP BY last_status
            """
        )
        count_rows = await cur.fetchall()

        await cur.execute(
            """
            SELECT source_type,
                   source_key,
                   last_source_version,
                   last_op_rank,
                   last_status,
                   last_error_code,
                   retry_count,
                   updated_at
            FROM knowledge.source_sync_state
            ORDER BY updated_at DESC, source_type ASC, source_key ASC
            LIMIT %(limit)s
            """,
            {"limit": capped_limit},
        )
        recent_rows = await cur.fetchall()

    counts_map = {str(row["last_status"]): int(row["cnt"]) for row in count_rows}
    worker_counts = WorkerSyncCounts(
        synced=counts_map.get(SyncStatus.SYNCED, 0),
        failed=counts_map.get(SyncStatus.FAILED, 0),
        dead_letter=counts_map.get(SyncStatus.DEAD_LETTER, 0),
    )

    recent_states = [
        SourceSyncStateSummary(
            source_type=str(row["source_type"]),
            source_key=str(row["source_key"]),
            last_source_version=int(row["last_source_version"]),
            last_op_rank=int(row["last_op_rank"]),
            last_status=SyncStatus(str(row["last_status"])),
            last_error_code=_sanitize_error_code(row["last_error_code"]),
            retry_count=int(row["retry_count"]),
            updated_at=row["updated_at"],
        )
        for row in recent_rows
    ]
    return KnowledgeSyncStatusResponse(
        worker_counts=worker_counts,
        recent_states=recent_states,
    )
