from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, and_, case, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.common.models import DomainOutbox
from app.shared.contracts.enums import OutboxStatus


@dataclass(frozen=True)
class ClaimedOutboxRow:
    id: int
    event_id: UUID
    source_type: str
    source_key: str
    source_record_id: int
    source_version: int
    op_type: str
    routing_key: str
    trace_id: str
    payload_json: dict[str, Any] | None
    content_hash: str | None
    retry_count: int
    max_retries: int
    lock_token: UUID
    created_at: datetime


async def expire_exhausted_leases(
    session: AsyncSession,
    *,
    lease_timeout_sec: int,
) -> None:
    lease_interval = func.make_interval(0, 0, 0, 0, 0, 0, lease_timeout_sec)
    # 리스가 만료되고 재시도 한도에 도달한 행을 DEAD_LETTER로 전환한다.
    expired_subq = (
        select(DomainOutbox.id)
        .where(
            DomainOutbox.status == OutboxStatus.PUBLISHING,
            DomainOutbox.locked_at < func.now() - lease_interval,
            DomainOutbox.retry_count + 1 >= DomainOutbox.max_retries,
        )
        .order_by(DomainOutbox.id.asc())
        .with_for_update(skip_locked=True)
    )
    await session.execute(
        update(DomainOutbox)
        .where(DomainOutbox.id.in_(expired_subq))
        .values(
            status=OutboxStatus.DEAD_LETTER,
            retry_count=DomainOutbox.retry_count + 1,
            lock_token=None,
            locked_at=None,
            last_error=func.coalesce(
                DomainOutbox.last_error,
                "Lease expired after maximum retries",
            ),
        )
    )


async def claim_outbox_batch(
    session: AsyncSession,
    *,
    batch_size: int,
    lease_timeout_sec: int,
) -> list[ClaimedOutboxRow]:
    lease_interval = func.make_interval(0, 0, 0, 0, 0, 0, lease_timeout_sec)
    # 발행 예정 PENDING 행과 리스가 만료된 재시도 가능 행을 선점한다.
    claimable_cte = (
        select(DomainOutbox.id)
        .where(
            or_(
                and_(
                    DomainOutbox.status == OutboxStatus.PENDING,
                    DomainOutbox.next_retry_at <= func.now(),
                ),
                and_(
                    DomainOutbox.status == OutboxStatus.PUBLISHING,
                    DomainOutbox.locked_at < func.now() - lease_interval,
                    DomainOutbox.retry_count + 1 < DomainOutbox.max_retries,
                ),
            )
        )
        .order_by(DomainOutbox.next_retry_at.asc(), DomainOutbox.id.asc())
        .with_for_update(skip_locked=True)
        .limit(batch_size)
        .cte("claimable")
    )

    claim_stmt = (
        update(DomainOutbox)
        .where(DomainOutbox.id == claimable_cte.c.id)
        .values(
            status=OutboxStatus.PUBLISHING,
            retry_count=case(
                (DomainOutbox.status == OutboxStatus.PUBLISHING, DomainOutbox.retry_count + 1),
                else_=DomainOutbox.retry_count,
            ),
            lock_token=func.gen_random_uuid(),
            locked_at=func.now(),
        )
        .returning(
            DomainOutbox.id,
            DomainOutbox.event_id,
            DomainOutbox.source_type,
            DomainOutbox.source_key,
            DomainOutbox.source_record_id,
            DomainOutbox.source_version,
            DomainOutbox.op_type,
            DomainOutbox.routing_key,
            DomainOutbox.trace_id,
            DomainOutbox.payload_json,
            DomainOutbox.content_hash,
            DomainOutbox.retry_count,
            DomainOutbox.max_retries,
            DomainOutbox.lock_token,
            DomainOutbox.created_at,
            DomainOutbox.next_retry_at,
        )
    )
    rows = list((await session.execute(claim_stmt)).mappings().all())
    rows.sort(key=lambda row: (row["next_retry_at"], int(row["id"])))
    return [
        ClaimedOutboxRow(
            id=int(row["id"]),
            event_id=row["event_id"],
            source_type=str(row["source_type"]),
            source_key=str(row["source_key"]),
            source_record_id=int(row["source_record_id"]),
            source_version=int(row["source_version"]),
            op_type=str(row["op_type"]),
            routing_key=str(row["routing_key"]),
            trace_id=str(row["trace_id"]),
            payload_json=dict(row["payload_json"]) if row["payload_json"] is not None else None,
            content_hash=str(row["content_hash"]) if row["content_hash"] is not None else None,
            retry_count=int(row["retry_count"]),
            max_retries=int(row["max_retries"]),
            lock_token=row["lock_token"],
            created_at=row["created_at"],
        )
        for row in rows
    ]


async def release_claimed_rows(
    session: AsyncSession,
    pairs: list[tuple[int, UUID]],
) -> None:
    if not pairs:
        return
    await session.execute(
        update(DomainOutbox)
        .where(
            tuple_(DomainOutbox.id, DomainOutbox.lock_token).in_(pairs),
            DomainOutbox.status == OutboxStatus.PUBLISHING,
        )
        .values(
            status=OutboxStatus.PENDING,
            lock_token=None,
            locked_at=None,
        )
    )


async def mark_outbox_published(
    session: AsyncSession,
    *,
    outbox_id: int,
    lock_token: UUID,
) -> bool:
    # PostgreSQL TOAST 비대화를 막기 위해 확정 시 payload_json을 비운다.
    result = await session.execute(
        update(DomainOutbox)
        .where(
            DomainOutbox.id == outbox_id,
            DomainOutbox.status == OutboxStatus.PUBLISHING,
            DomainOutbox.lock_token == lock_token,
        )
        .values(
            status=OutboxStatus.PUBLISHED,
            published_at=func.now(),
            payload_json=None,
            lock_token=None,
            locked_at=None,
            last_error=None,
        )
    )
    return int(cast(CursorResult[Any], result).rowcount or 0) == 1


async def mark_outbox_dead_letter(
    session: AsyncSession,
    *,
    outbox_id: int,
    lock_token: UUID,
    last_error: str,
    retry_count: int | None = None,
) -> None:
    values: dict[str, Any] = {
        "status": OutboxStatus.DEAD_LETTER,
        "lock_token": None,
        "locked_at": None,
        "last_error": last_error,
    }
    if retry_count is not None:
        values["retry_count"] = retry_count
    await session.execute(
        update(DomainOutbox)
        .where(
            DomainOutbox.id == outbox_id,
            DomainOutbox.status == OutboxStatus.PUBLISHING,
            DomainOutbox.lock_token == lock_token,
        )
        .values(**values)
    )


async def schedule_outbox_retry(
    session: AsyncSession,
    *,
    outbox_id: int,
    lock_token: UUID,
    next_retry_count: int,
    backoff_sec: float,
    last_error: str,
) -> None:
    await session.execute(
        update(DomainOutbox)
        .where(
            DomainOutbox.id == outbox_id,
            DomainOutbox.status == OutboxStatus.PUBLISHING,
            DomainOutbox.lock_token == lock_token,
        )
        .values(
            status=OutboxStatus.PENDING,
            retry_count=next_retry_count,
            lock_token=None,
            locked_at=None,
            next_retry_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, backoff_sec),
            last_error=last_error,
        )
    )
