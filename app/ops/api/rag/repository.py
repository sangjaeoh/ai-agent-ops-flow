from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.common.models import DomainOutbox
from app.shared.contracts.enums import OutboxStatus


async def get_ops_outbox_summary(session: AsyncSession) -> dict[str, int]:
    # knowledge 스키마에 접근하지 않고 ops.domain_outbox 적체 건수만 집계한다.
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
