from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.worker.models import RagChunk, SourceSyncState
from app.shared.contracts.enums import SyncStatus

UPSERT_CHUNK_BATCH_SIZE = 32


def _logical_lock_key(source_type: str, source_key: str) -> str:
    return f"knowledge:{source_type}:{source_key}"


async def fetch_sync_watermark(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
) -> tuple[int, int] | None:
    row = (
        await session.execute(
            select(
                SourceSyncState.last_source_version,
                SourceSyncState.last_op_rank,
            ).where(
                SourceSyncState.source_type == source_type,
                SourceSyncState.source_key == source_key,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return int(row.last_source_version), int(row.last_op_rank)


async def lock_and_fetch_sync_watermark(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
) -> tuple[int, int] | None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
        {"lock_key": _logical_lock_key(source_type, source_key)},
    )
    state_row = (
        await session.execute(
            select(
                SourceSyncState.last_source_version,
                SourceSyncState.last_op_rank,
            )
            .where(
                SourceSyncState.source_type == source_type,
                SourceSyncState.source_key == source_key,
            )
            .with_for_update()
        )
    ).one_or_none()
    if state_row is None:
        return None
    return int(state_row.last_source_version), int(state_row.last_op_rank)


async def deactivate_active_chunks(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
) -> int:
    result = await session.execute(
        update(RagChunk)
        .where(
            RagChunk.source_type == source_type,
            RagChunk.source_key == source_key,
            RagChunk.is_active.is_(True),
        )
        .values(is_active=False)
    )
    return int(cast(CursorResult[Any], result).rowcount or 0)


async def upsert_rag_chunks(
    session: AsyncSession,
    chunk_rows: list[dict[str, Any]],
    *,
    batch_size: int = UPSERT_CHUNK_BATCH_SIZE,
) -> None:
    # 생성 컬럼 tsv_content는 DB가 자동 갱신하므로 명시적으로 제외한다.
    for start in range(0, len(chunk_rows), batch_size):
        batch = chunk_rows[start : start + batch_size]
        insert_stmt = pg_insert(RagChunk).values(batch)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=["source_type", "source_key", "source_version", "chunk_index"],
            set_={
                "source_record_id": insert_stmt.excluded.source_record_id,
                "section_title": insert_stmt.excluded.section_title,
                "content": insert_stmt.excluded.content,
                "tokenized_content": insert_stmt.excluded.tokenized_content,
                "embedding": insert_stmt.excluded.embedding,
                "content_hash": insert_stmt.excluded.content_hash,
                "is_active": True,
                "metadata": insert_stmt.excluded.metadata,
            },
        )
        # 마지막 자투리 배치는 SQLAlchemy 컴파일 캐시 오염을 막기 위해 캐시를 우회한다.
        if len(batch) < batch_size:
            await session.execute(upsert_stmt, execution_options={"compiled_cache": None})
        else:
            await session.execute(upsert_stmt)


async def upsert_synced_state(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
    source_version: int,
    op_rank: int,
    content_hash: str | None,
    event_id: UUID,
) -> None:
    state_insert = pg_insert(SourceSyncState).values(
        source_type=source_type,
        source_key=source_key,
        last_source_version=source_version,
        last_op_rank=op_rank,
        last_content_hash=content_hash,
        last_event_id=event_id,
        last_status=SyncStatus.SYNCED,
        last_error_code=None,
        retry_count=0,
        updated_at=func.now(),
    )
    await session.execute(
        state_insert.on_conflict_do_update(
            index_elements=["source_type", "source_key"],
            set_={
                "last_source_version": state_insert.excluded.last_source_version,
                "last_op_rank": state_insert.excluded.last_op_rank,
                "last_content_hash": state_insert.excluded.last_content_hash,
                "last_event_id": state_insert.excluded.last_event_id,
                "last_status": SyncStatus.SYNCED,
                "last_error_code": None,
                "retry_count": 0,
                "updated_at": func.now(),
            },
        )
    )


async def insert_failure_sentinel_state(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
    event_id: UUID,
    last_status: str,
    error_code: str,
    retry_count: int,
) -> None:
    # 첫 실패 시 (0, 0) 센티넬을 삽입해 재시도나 DLQ 재처리가 stale로 오판되지 않게 한다.
    await session.execute(
        insert(SourceSyncState).values(
            source_type=source_type,
            source_key=source_key,
            last_source_version=0,
            last_op_rank=0,
            last_content_hash=None,
            last_event_id=event_id,
            last_status=last_status,
            last_error_code=error_code,
            retry_count=retry_count,
            updated_at=func.now(),
        )
    )


async def update_failure_state(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
    event_id: UUID,
    last_status: str,
    error_code: str,
    retry_count: int,
) -> None:
    await session.execute(
        update(SourceSyncState)
        .where(
            SourceSyncState.source_type == source_type,
            SourceSyncState.source_key == source_key,
        )
        .values(
            last_event_id=event_id,
            last_status=last_status,
            last_error_code=error_code,
            retry_count=retry_count,
            updated_at=func.now(),
        )
    )
