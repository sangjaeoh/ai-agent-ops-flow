from __future__ import annotations

import uuid
from datetime import UTC

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.contracts.enums import OutboxStatus
from app.shared.contracts.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.db.outbox import DomainOutbox
from app.shared.runtime.logging import trace_id_var


def resolve_trace_id() -> str:
    current = (trace_id_var.get() or "").strip()
    return current[:64] if current else uuid.uuid4().hex


def precheck_body_size(body: str) -> None:
    """DB 트랜잭션이나 락을 잡기 전에 200 KiB UTF-8을 초과하는 본문을 사전 차단한다."""
    body_bytes = len(body.encode("utf-8"))
    if body_bytes > MAX_EVENT_PAYLOAD_BYTES:
        raise EventPayloadTooLargeError(body_bytes, MAX_EVENT_PAYLOAD_BYTES)


async def insert_domain_outbox(session: AsyncSession, event: KnowledgeSyncEvent) -> None:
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
