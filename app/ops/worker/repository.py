from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, and_, case, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.common.models import DomainOutbox
from app.shared.contracts.enums import OutboxStatus

_LEASE_EXPIRED_DEFAULT_ERROR = "Lease expired after maximum retries"


@dataclass(frozen=True, slots=True)
class ClaimedOutboxRow:
    id: UUID
    source_type: str
    source_key: str
    source_version: int
    op_type: str
    trace_id: str
    payload_json: dict[str, Any] | None
    content_hash: str | None
    retry_count: int
    max_retries: int
    lock_token: UUID
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DeadLetteredOutboxRow:
    id: UUID
    source_type: str
    source_key: str
    trace_id: str
    last_error: str


async def claim_outbox_batch(
    session: AsyncSession,
    *,
    batch_size: int,
    lease_timeout_sec: int,
) -> tuple[list[ClaimedOutboxRow], list[DeadLetteredOutboxRow]]:
    """단일 CTE로 대기·만료 아웃박스 행을 선점하고, 리스 만료 한도 초과 행은 DEAD_LETTER로 전환한다."""
    lease_interval = func.make_interval(0, 0, 0, 0, 0, 0, lease_timeout_sec)
    claimable_cte = (
        select(
            DomainOutbox.id.label("id"),
            DomainOutbox.available_at.label("claimed_available_at"),
        )
        .where(
            DomainOutbox.status.in_((OutboxStatus.PENDING, OutboxStatus.PUBLISHING)),
            DomainOutbox.available_at <= func.now(),
        )
        .order_by(DomainOutbox.available_at.asc(), DomainOutbox.id.asc())
        .with_for_update(skip_locked=True)
        .limit(batch_size)
        .cte("claimable")
    )

    is_expired_dead_letter = and_(
        DomainOutbox.status == OutboxStatus.PUBLISHING,
        DomainOutbox.retry_count + 1 >= DomainOutbox.max_retries,
    )
    is_expired_reclaim = DomainOutbox.status == OutboxStatus.PUBLISHING

    claim_stmt = (
        update(DomainOutbox)
        .where(DomainOutbox.id == claimable_cte.c.id)
        .values(
            status=case(
                (is_expired_dead_letter, OutboxStatus.DEAD_LETTER),
                else_=OutboxStatus.PUBLISHING,
            ),
            retry_count=case(
                (is_expired_reclaim, DomainOutbox.retry_count + 1),
                else_=DomainOutbox.retry_count,
            ),
            lock_token=case(
                (is_expired_dead_letter, None),
                else_=func.gen_random_uuid(),
            ),
            available_at=case(
                (is_expired_dead_letter, DomainOutbox.available_at),
                else_=func.now() + lease_interval,
            ),
            last_error=case(
                (
                    is_expired_dead_letter,
                    func.coalesce(
                        func.nullif(func.btrim(DomainOutbox.last_error), ""),
                        _LEASE_EXPIRED_DEFAULT_ERROR,
                    ),
                ),
                else_=DomainOutbox.last_error,
            ),
        )
        .returning(
            DomainOutbox.id,
            DomainOutbox.source_type,
            DomainOutbox.source_key,
            DomainOutbox.source_version,
            DomainOutbox.op_type,
            DomainOutbox.trace_id,
            DomainOutbox.payload_json,
            DomainOutbox.content_hash,
            DomainOutbox.status,
            DomainOutbox.retry_count,
            DomainOutbox.max_retries,
            DomainOutbox.lock_token,
            DomainOutbox.last_error,
            DomainOutbox.created_at,
            claimable_cte.c.claimed_available_at,
        )
    )
    rows = list((await session.execute(claim_stmt)).mappings().all())
    rows.sort(key=lambda row: (row["claimed_available_at"], row["id"]))

    claimed: list[ClaimedOutboxRow] = []
    dead_lettered: list[DeadLetteredOutboxRow] = []
    for row in rows:
        if row["status"] == OutboxStatus.DEAD_LETTER:
            dead_lettered.append(
                DeadLetteredOutboxRow(
                    id=row["id"],
                    source_type=str(row["source_type"]),
                    source_key=str(row["source_key"]),
                    trace_id=str(row["trace_id"]),
                    last_error=str(row["last_error"] or _LEASE_EXPIRED_DEFAULT_ERROR),
                )
            )
            continue
        claimed.append(
            ClaimedOutboxRow(
                id=row["id"],
                source_type=str(row["source_type"]),
                source_key=str(row["source_key"]),
                source_version=int(row["source_version"]),
                op_type=str(row["op_type"]),
                trace_id=str(row["trace_id"]),
                payload_json=dict(row["payload_json"]) if row["payload_json"] is not None else None,
                content_hash=str(row["content_hash"]) if row["content_hash"] is not None else None,
                retry_count=int(row["retry_count"]),
                max_retries=int(row["max_retries"]),
                lock_token=row["lock_token"],
                created_at=row["created_at"],
            )
        )
    return claimed, dead_lettered


async def release_claimed_rows(
    session: AsyncSession,
    pairs: list[tuple[UUID, UUID]],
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
            available_at=func.now(),
        )
    )


async def mark_outbox_published(
    session: AsyncSession,
    *,
    outbox_id: UUID,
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
            last_error=None,
        )
    )
    return int(cast(CursorResult[Any], result).rowcount or 0) == 1


async def mark_outbox_dead_letter(
    session: AsyncSession,
    *,
    outbox_id: UUID,
    lock_token: UUID,
    last_error: str,
    retry_count: int | None = None,
) -> None:
    safe_error = last_error.strip() or "Outbox dead-lettered without error details"
    values: dict[str, Any] = {
        "status": OutboxStatus.DEAD_LETTER,
        "lock_token": None,
        "last_error": safe_error,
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
    outbox_id: UUID,
    lock_token: UUID,
    next_retry_count: int,
    backoff_sec: float,
    last_error: str,
) -> None:
    safe_error = last_error.strip() or "Outbox publish failed"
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
            available_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, backoff_sec),
            last_error=safe_error,
        )
    )
