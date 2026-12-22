from __future__ import annotations

from typing import Any

from psycopg_pool import AsyncConnectionPool

from app.knowledge.api.sync.repository import (
    DEFAULT_DB_STATEMENT_TIMEOUT_MS,
    fetch_sync_status_snapshot,
)
from app.shared.contracts.enums import SyncErrorCode, SyncStatus
from app.shared.contracts.retrieval import (
    KnowledgeSyncStatusResponse,
    SourceSyncStateSummary,
    WorkerSyncCounts,
)


def _sanitize_error_code(raw: str | None) -> SyncErrorCode | None:
    # 외부 응답에는 표준 오류 코드만 노출한다.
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
    pool: AsyncConnectionPool[Any],
    *,
    limit: int = 20,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> KnowledgeSyncStatusResponse:
    capped_limit = max(1, min(100, limit))
    count_rows, recent_rows = await fetch_sync_status_snapshot(
        pool,
        limit=capped_limit,
        statement_timeout_ms=statement_timeout_ms,
    )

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
