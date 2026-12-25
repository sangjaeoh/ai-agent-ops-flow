from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.common.models import DomainOutbox
from app.shared.contracts.enums import OutboxStatus


async def get_ops_outbox_summary(session: AsyncSession) -> dict[str, int]:
    # WHY: PUBLISHED 테이블 풀스캔을 막기 위해 두 부분 인덱스(claimable, dead_letter)를 각각 스캔한다.
    claimable_rows = (
        await session.execute(
            select(DomainOutbox.status, func.count().label("cnt"))
            .where(DomainOutbox.status.in_((OutboxStatus.PENDING, OutboxStatus.PUBLISHING)))
            .group_by(DomainOutbox.status)
        )
    ).all()
    counts = {str(row.status): int(row.cnt) for row in claimable_rows}
    dead_letter_count = int(
        (
            await session.execute(select(func.count()).where(DomainOutbox.status == OutboxStatus.DEAD_LETTER))
        ).scalar_one()
    )
    return {
        "outbox_pending": counts.get(OutboxStatus.PENDING, 0),
        "outbox_publishing": counts.get(OutboxStatus.PUBLISHING, 0),
        "outbox_dead_letter": dead_letter_count,
    }
