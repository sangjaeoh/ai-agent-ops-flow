from __future__ import annotations

import uuid
from datetime import UTC

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.domain.models import BoardPost, DomainOutbox
from app.shared.enums import OpType, OutboxStatus, SourceType
from app.shared.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    EventMetadata,
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.logging import trace_id_var

# Unbounded-table safety cap for internal list queries (preserves current REST API contract;
# future cursor-based pagination can replace this bound without schema changes).
DEFAULT_LIST_LIMIT = 500


class RepositoryNotFoundError(Exception):
    """대상 도메인 엔티티가 없거나 이미 삭제·비활성 상태일 때 발생한다."""


class OptimisticLockConflictError(Exception):
    """낙관적 버전 잠금 또는 개정판 고유 제약이 충돌할 때 발생한다."""


def _resolve_trace_id() -> str:
    current = (trace_id_var.get() or "").strip()
    return current[:64] if current else uuid.uuid4().hex


def _precheck_body_size(body: str) -> None:
    """DB 트랜잭션이나 락을 잡기 전에 200 KiB UTF-8을 초과하는 본문을 사전 차단한다."""
    body_bytes = len(body.encode("utf-8"))
    if body_bytes > MAX_EVENT_PAYLOAD_BYTES:
        raise EventPayloadTooLargeError(body_bytes, MAX_EVENT_PAYLOAD_BYTES)


def _build_board_post_upsert_event(
    post: BoardPost,
    *,
    content_hash: str,
    trace_id: str,
) -> KnowledgeSyncEvent:
    """`BOARD_POST` 생성·수정 트랜잭션에서 공유하는 표준 UPSERT 동기화 이벤트를 조립한다."""
    return KnowledgeSyncEvent(
        source_type=SourceType.BOARD_POST,
        source_key=str(post.id),
        source_record_id=int(post.id),
        source_version=int(post.version),
        op_type=OpType.UPSERT,
        op_rank=0,
        content_hash=content_hash,
        trace_id=trace_id,
        payload=EventPayload(
            title=post.title,
            body=post.content,
            metadata=EventMetadata(
                department=post.department,
                category=post.category,
                seed_key=post.seed_key,
            ),
        ),
    )


async def _insert_domain_outbox(session: AsyncSession, event: KnowledgeSyncEvent) -> None:
    """200 KiB UTF-8 크기 제한을 검증한 뒤 `ops.domain_outbox`에 이벤트를 삽입한다."""
    occurred_at_utc = (
        event.occurred_at.astimezone(UTC)
        if event.occurred_at.tzinfo is not None
        else event.occurred_at.replace(tzinfo=UTC)
    )
    normalized_event = event.model_copy(update={"occurred_at": occurred_at_utc})
    serialize_event_checked(normalized_event)
    payload_dict = normalized_event.payload.model_dump(mode="json") if normalized_event.payload is not None else None
    await session.execute(
        insert(DomainOutbox).values(
            event_id=normalized_event.event_id,
            source_type=normalized_event.source_type,
            source_key=normalized_event.source_key,
            source_record_id=normalized_event.source_record_id,
            source_version=normalized_event.source_version,
            op_type=normalized_event.op_type,
            routing_key=normalized_event.routing_key,
            trace_id=normalized_event.trace_id,
            payload_json=payload_dict,
            content_hash=normalized_event.content_hash,
            status=OutboxStatus.PENDING,
            created_at=occurred_at_utc,
        )
    )


async def get_ops_outbox_summary(session: AsyncSession) -> dict[str, int]:
    """knowledge 스키마에 접근하지 않고 `ops.domain_outbox` 적체 건수만 집계한다."""
    rows = (
        await session.execute(
            select(DomainOutbox.status, func.count().label("cnt"))
            .where(DomainOutbox.status.in_((OutboxStatus.PENDING, OutboxStatus.PUBLISHING, OutboxStatus.DEAD_LETTER)))
            .group_by(DomainOutbox.status)
        )
    ).all()
    counts = {str(row.status): int(row.cnt) for row in rows}
    return {
        "outbox_pending": counts.get(OutboxStatus.PENDING, 0),
        "outbox_publishing": counts.get(OutboxStatus.PUBLISHING, 0),
        "outbox_dead_letter": counts.get(OutboxStatus.DEAD_LETTER, 0),
    }
