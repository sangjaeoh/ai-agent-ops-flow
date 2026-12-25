from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.worker.models import RagChunk, SourceDocument
from app.shared.contracts.enums import ServingStatus, SyncStatus
from app.shared.contracts.ids import new_uuidv7

UPSERT_CHUNK_BATCH_SIZE = 32


@dataclass(frozen=True, slots=True)
class LockedSourceDocument:
    id: UUID
    serving_version: int
    serving_op_rank: int
    last_attempt_version: int
    last_attempt_op_rank: int
    last_attempt_status: str | None
    retry_count: int


def _to_locked_source_document(row: Any) -> LockedSourceDocument:
    return LockedSourceDocument(
        id=row.id,
        serving_version=int(row.serving_version),
        serving_op_rank=int(row.serving_op_rank),
        last_attempt_version=int(row.last_attempt_version),
        last_attempt_op_rank=int(row.last_attempt_op_rank),
        last_attempt_status=str(row.last_attempt_status) if row.last_attempt_status is not None else None,
        retry_count=int(row.retry_count),
    )


async def fetch_sync_watermark(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
) -> tuple[int, int] | None:
    # INVARIANT: 임베딩 전 stale 검사는 서빙 축만 참조해야 실패 재시도 이벤트가 stale로 드롭되지 않는다.
    row = (
        await session.execute(
            select(
                SourceDocument.serving_version,
                SourceDocument.serving_op_rank,
            ).where(
                SourceDocument.source_type == source_type,
                SourceDocument.source_key == source_key,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return int(row.serving_version), int(row.serving_op_rank)


async def lock_or_create_source_document(
    session: AsyncSession,
    *,
    source_type: str,
    source_key: str,
) -> LockedSourceDocument:
    """Fast-Path SELECT FOR UPDATE 후 미존재 시에만 앵커 행을 생성해 직렬화 행 락을 획득한다."""
    # WHY: raw_body TOAST 읽기를 차단하기 위해 명시 컬럼만 조회한다.
    lock_stmt = (
        select(
            SourceDocument.id,
            SourceDocument.serving_version,
            SourceDocument.serving_op_rank,
            SourceDocument.last_attempt_version,
            SourceDocument.last_attempt_op_rank,
            SourceDocument.last_attempt_status,
            SourceDocument.retry_count,
        )
        .where(
            SourceDocument.source_type == source_type,
            SourceDocument.source_key == source_key,
        )
        .with_for_update()
    )
    row = (await session.execute(lock_stmt)).one_or_none()
    if row is not None:
        return _to_locked_source_document(row)

    await session.execute(
        pg_insert(SourceDocument)
        .values(
            id=new_uuidv7(),
            source_type=source_type,
            source_key=source_key,
        )
        .on_conflict_do_nothing(index_elements=[SourceDocument.source_type, SourceDocument.source_key])
    )
    locked = (await session.execute(lock_stmt)).one()
    return _to_locked_source_document(locked)


async def delete_document_chunks(
    session: AsyncSession,
    *,
    source_document_id: UUID,
) -> int:
    result = await session.execute(delete(RagChunk).where(RagChunk.source_document_id == source_document_id))
    return int(cast(CursorResult[Any], result).rowcount or 0)


async def insert_rag_chunks(
    session: AsyncSession,
    chunk_rows: list[dict[str, Any]],
    *,
    batch_size: int = UPSERT_CHUNK_BATCH_SIZE,
) -> None:
    # 생성 컬럼 tsv_content는 DB가 자동 갱신하므로 명시적으로 제외한다.
    for start in range(0, len(chunk_rows), batch_size):
        batch = chunk_rows[start : start + batch_size]
        stmt = insert(RagChunk).values(batch)
        # 마지막 자투리 배치는 SQLAlchemy 컴파일 캐시 오염을 막기 위해 캐시를 우회한다.
        if len(batch) < batch_size:
            await session.execute(stmt, execution_options={"compiled_cache": None})
        else:
            await session.execute(stmt)


async def mark_source_document_upserted(
    session: AsyncSession,
    *,
    doc: LockedSourceDocument,
    title: str,
    raw_body: str,
    metadata: dict[str, Any],
    source_version: int,
    op_rank: int,
    content_hash: str,
    event_id: UUID,
) -> None:
    values: dict[str, Any] = {
        "title": title,
        "raw_body": raw_body,
        "metadata_": metadata,
        "serving_status": ServingStatus.ACTIVE,
        "serving_version": source_version,
        "serving_op_rank": op_rank,
        "serving_content_hash": content_hash,
        "serving_event_id": event_id,
        "serving_updated_at": func.now(),
        "updated_at": func.now(),
    }
    # INVARIANT: 지연된 구버전 성공이 이미 확정된 최신 버전 FAILED/DEAD_LETTER 시도를 덮어쓰지 않도록 조건부 갱신한다.
    if (source_version, op_rank) >= (doc.last_attempt_version, doc.last_attempt_op_rank):
        values.update(
            {
                "last_attempt_version": source_version,
                "last_attempt_op_rank": op_rank,
                "last_attempt_event_id": event_id,
                "last_attempt_status": SyncStatus.SYNCED,
                "last_error_code": None,
                "retry_count": 0,
                "last_attempted_at": func.now(),
            }
        )
    await session.execute(update(SourceDocument).where(SourceDocument.id == doc.id).values(**values))


async def mark_source_document_deleted(
    session: AsyncSession,
    *,
    doc: LockedSourceDocument,
    source_version: int,
    op_rank: int,
    event_id: UUID,
) -> None:
    values: dict[str, Any] = {
        "raw_body": None,
        "serving_status": ServingStatus.DELETED,
        "serving_version": source_version,
        "serving_op_rank": op_rank,
        "serving_content_hash": None,
        "serving_event_id": event_id,
        "serving_updated_at": func.now(),
        "updated_at": func.now(),
    }
    if (source_version, op_rank) >= (doc.last_attempt_version, doc.last_attempt_op_rank):
        values.update(
            {
                "last_attempt_version": source_version,
                "last_attempt_op_rank": op_rank,
                "last_attempt_event_id": event_id,
                "last_attempt_status": SyncStatus.SYNCED,
                "last_error_code": None,
                "retry_count": 0,
                "last_attempted_at": func.now(),
            }
        )
    await session.execute(update(SourceDocument).where(SourceDocument.id == doc.id).values(**values))


async def record_source_document_failure(
    session: AsyncSession,
    *,
    doc: LockedSourceDocument,
    source_version: int,
    op_rank: int,
    event_id: UUID,
    last_status: str,
    error_code: str,
    next_retry_count: int,
) -> None:
    incoming = (source_version, op_rank)
    if incoming <= (doc.serving_version, doc.serving_op_rank):
        return
    if incoming < (doc.last_attempt_version, doc.last_attempt_op_rank):
        return

    same_attempt = incoming == (doc.last_attempt_version, doc.last_attempt_op_rank)
    effective_status = (
        SyncStatus.DEAD_LETTER
        if same_attempt and doc.last_attempt_status == SyncStatus.DEAD_LETTER and last_status == SyncStatus.FAILED
        else last_status
    )
    retry_expr: Any = func.greatest(SourceDocument.retry_count, next_retry_count) if same_attempt else next_retry_count

    await session.execute(
        update(SourceDocument)
        .where(SourceDocument.id == doc.id)
        .values(
            last_attempt_version=source_version,
            last_attempt_op_rank=op_rank,
            last_attempt_event_id=event_id,
            last_attempt_status=effective_status,
            last_error_code=error_code,
            retry_count=retry_expr,
            last_attempted_at=func.now(),
            updated_at=func.now(),
        )
    )
