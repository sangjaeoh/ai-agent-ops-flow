from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.policies.models import PolicyDoc

logger = logging.getLogger(__name__)

# 무제한 전체 조회를 막기 위한 내부 안전 상한
DEFAULT_LIST_LIMIT = 500


@dataclass(frozen=True, slots=True)
class DeactivatedPolicyRow:
    id: int
    version: int


async def fetch_active_policies(
    session: AsyncSession,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[PolicyDoc]:
    capped_limit = max(1, limit)
    stmt = select(PolicyDoc).where(PolicyDoc.is_active.is_(True)).order_by(PolicyDoc.doc_code.asc()).limit(capped_limit)
    rows = list((await session.execute(stmt)).scalars().all())
    if len(rows) >= capped_limit:
        logger.warning(
            "활성 규정 목록 조회가 안전 상한(%d건)에 도달함",
            capped_limit,
            extra={"event": "policies_list_limit_reached", "limit": capped_limit},
        )
    return rows


async def acquire_policy_doc_lock(session: AsyncSession, doc_code: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('policy_docs:' || :doc_code))"),
        {"doc_code": doc_code},
    )


async def get_max_policy_version(session: AsyncSession, doc_code: str) -> int:
    max_version = (
        await session.execute(
            select(func.coalesce(func.max(PolicyDoc.version), 0)).where(PolicyDoc.doc_code == doc_code)
        )
    ).scalar_one()
    return int(max_version)


async def deactivate_active_policies(session: AsyncSession, doc_code: str) -> None:
    await session.execute(
        update(PolicyDoc).where(PolicyDoc.doc_code == doc_code, PolicyDoc.is_active.is_(True)).values(is_active=False)
    )


async def insert_policy_doc(
    session: AsyncSession,
    *,
    doc_code: str,
    title: str,
    version: int,
    content_md: str,
    effective_date: date,
) -> PolicyDoc:
    inserted = (
        await session.execute(
            insert(PolicyDoc)
            .values(
                doc_code=doc_code,
                title=title,
                version=version,
                content_md=content_md,
                effective_date=effective_date,
                is_active=True,
            )
            .returning(PolicyDoc)
        )
    ).scalar_one_or_none()
    if inserted is None:
        raise RuntimeError("Expected RETURNING row from INSERT")
    return inserted


async def deactivate_active_policy_returning(
    session: AsyncSession,
    doc_code: str,
) -> DeactivatedPolicyRow | None:
    deactivated = (
        await session.execute(
            update(PolicyDoc)
            .where(PolicyDoc.doc_code == doc_code, PolicyDoc.is_active.is_(True))
            .values(is_active=False)
            .returning(PolicyDoc.id, PolicyDoc.version)
        )
    ).one_or_none()
    if deactivated is None:
        return None
    return DeactivatedPolicyRow(id=int(deactivated.id), version=int(deactivated.version))
