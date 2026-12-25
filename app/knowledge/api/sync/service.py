from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge.api.sync.repository import (
    DEFAULT_DB_STATEMENT_TIMEOUT_MS,
    configure_sync_read_transaction,
    fetch_sync_status_snapshot,
)
from app.shared.contracts.enums import ServingStatus, SyncErrorCode, SyncStatus
from app.shared.contracts.retrieval import (
    KnowledgeSyncStatusResponse,
    ServingSyncCounts,
    SourceSyncStateSummary,
    WorkerSyncCounts,
)


def sanitize_sync_error_code(raw: str | None) -> SyncErrorCode | None:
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


def build_sync_status_response(
    worker_count_rows: Sequence[Mapping[str, Any]],
    serving_count_rows: Sequence[Mapping[str, Any]],
    recent_rows: Sequence[Mapping[str, Any]],
) -> KnowledgeSyncStatusResponse:
    worker_map = {str(row["last_attempt_status"]): int(row["cnt"]) for row in worker_count_rows}
    worker_counts = WorkerSyncCounts(
        synced=worker_map.get(SyncStatus.SYNCED, 0),
        failed=worker_map.get(SyncStatus.FAILED, 0),
        dead_letter=worker_map.get(SyncStatus.DEAD_LETTER, 0),
    )

    serving_map = {str(row["serving_status"]): int(row["cnt"]) for row in serving_count_rows}
    serving_counts = ServingSyncCounts(
        active=serving_map.get(ServingStatus.ACTIVE, 0),
        deleted=serving_map.get(ServingStatus.DELETED, 0),
        none=serving_map.get(ServingStatus.NONE, 0),
    )

    recent_states = [
        SourceSyncStateSummary(
            source_type=str(row["source_type"]),
            source_key=str(row["source_key"]),
            title=str(row["title"]) if row["title"] is not None else None,
            serving_status=ServingStatus(str(row["serving_status"])),
            serving_version=int(row["serving_version"]),
            serving_op_rank=int(row["serving_op_rank"]),
            last_attempt_version=int(row["last_attempt_version"]),
            last_attempt_op_rank=int(row["last_attempt_op_rank"]),
            last_attempt_status=SyncStatus(str(row["last_attempt_status"])),
            last_error_code=sanitize_sync_error_code(row["last_error_code"]),
            retry_count=int(row["retry_count"]),
            updated_at=row["updated_at"],
        )
        for row in recent_rows
    ]
    return KnowledgeSyncStatusResponse(
        worker_counts=worker_counts,
        serving_counts=serving_counts,
        recent_states=recent_states,
    )


async def get_knowledge_sync_status(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    limit: int = 20,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> KnowledgeSyncStatusResponse:
    capped_limit = max(1, min(100, limit))
    async with session_factory() as session, session.begin():
        await configure_sync_read_transaction(session, statement_timeout_ms=statement_timeout_ms)
        worker_count_rows, serving_count_rows, recent_rows = await fetch_sync_status_snapshot(
            session,
            limit=capped_limit,
        )
    return build_sync_status_response(worker_count_rows, serving_count_rows, recent_rows)
