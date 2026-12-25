from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.ops.api.policies.models import Policy, PolicyRevision

_SET_READ_SNAPSHOT_SQL = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


@dataclass(frozen=True, slots=True)
class ActivePolicyRow:
    id: UUID
    revision_id: UUID
    doc_code: str
    title: str
    version: int
    content_md: str
    effective_date: date
    is_active: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BumpedPolicyRow:
    id: UUID
    version: int


@dataclass(frozen=True, slots=True)
class ActivePolicyLockRow:
    id: UUID
    current_version: int


async def configure_policies_read_snapshot(session: AsyncSession) -> None:
    await session.execute(_SET_READ_SNAPSHOT_SQL)


async def count_active_policies(session: AsyncSession) -> int:
    return int(
        (
            await session.execute(select(func.count()).select_from(Policy).where(Policy.current_version.is_not(None)))
        ).scalar_one()
    )


def _to_active_policy_row(row: Any) -> ActivePolicyRow:
    return ActivePolicyRow(
        id=row.id,
        revision_id=row.revision_id,
        doc_code=str(row.doc_code),
        title=str(row.title),
        version=int(row.version),
        content_md=str(row.content_md),
        effective_date=row.effective_date,
        is_active=True,
        created_at=row.created_at,
    )


def _active_policy_base_select() -> Select[UUID, UUID, str, str, int, str, date, datetime]:
    return (
        select(
            Policy.id,
            PolicyRevision.id.label("revision_id"),
            Policy.doc_code,
            PolicyRevision.title,
            PolicyRevision.version,
            PolicyRevision.content_md,
            PolicyRevision.effective_date,
            PolicyRevision.created_at,
        )
        .join(
            PolicyRevision,
            and_(
                PolicyRevision.policy_id == Policy.id,
                PolicyRevision.version == Policy.current_version,
            ),
        )
        .where(Policy.current_version.is_not(None))
    )


async def fetch_active_policies(
    session: AsyncSession,
    *,
    limit: int = 20,
    offset: int = 0,
) -> list[ActivePolicyRow]:
    stmt = _active_policy_base_select().order_by(Policy.doc_code.asc()).offset(max(0, offset)).limit(max(1, limit))
    rows = (await session.execute(stmt)).all()
    return [_to_active_policy_row(row) for row in rows]


async def fetch_active_policy_by_code(session: AsyncSession, doc_code: str) -> ActivePolicyRow | None:
    row = (await session.execute(_active_policy_base_select().where(Policy.doc_code == doc_code))).one_or_none()
    if row is None:
        return None
    return _to_active_policy_row(row)


async def exists_active_policy_by_code(session: AsyncSession, doc_code: str) -> bool:
    found = (
        await session.execute(select(Policy.id).where(Policy.doc_code == doc_code, Policy.current_version.is_not(None)))
    ).scalar_one_or_none()
    return found is not None


async def bump_existing_policy_version(
    session: AsyncSession,
    *,
    doc_code: str,
    actor_user_id: UUID,
) -> BumpedPolicyRow | None:
    row = (
        await session.execute(
            update(Policy)
            .where(Policy.doc_code == doc_code)
            .values(
                latest_version=Policy.latest_version + 1,
                current_version=Policy.latest_version + 1,
                updated_by_user_id=actor_user_id,
                updated_at=func.now(),
            )
            .returning(Policy.id, Policy.latest_version)
        )
    ).one_or_none()
    if row is None:
        return None
    return BumpedPolicyRow(id=row.id, version=int(row.latest_version))


async def reactivate_inactive_policy_version(
    session: AsyncSession,
    *,
    doc_code: str,
    actor_user_id: UUID,
) -> BumpedPolicyRow | None:
    row = (
        await session.execute(
            update(Policy)
            .where(Policy.doc_code == doc_code, Policy.current_version.is_(None))
            .values(
                latest_version=Policy.latest_version + 1,
                current_version=Policy.latest_version + 1,
                updated_by_user_id=actor_user_id,
                updated_at=func.now(),
            )
            .returning(Policy.id, Policy.latest_version)
        )
    ).one_or_none()
    if row is None:
        return None
    return BumpedPolicyRow(id=row.id, version=int(row.latest_version))


async def bump_policy_if_current_version(
    session: AsyncSession,
    *,
    doc_code: str,
    expected_version: int,
    actor_user_id: UUID,
) -> BumpedPolicyRow | None:
    row = (
        await session.execute(
            update(Policy)
            .where(Policy.doc_code == doc_code, Policy.current_version == expected_version)
            .values(
                latest_version=Policy.latest_version + 1,
                current_version=Policy.latest_version + 1,
                updated_by_user_id=actor_user_id,
                updated_at=func.now(),
            )
            .returning(Policy.id, Policy.latest_version)
        )
    ).one_or_none()
    if row is None:
        return None
    return BumpedPolicyRow(id=row.id, version=int(row.latest_version))


async def lock_active_policy_by_code(session: AsyncSession, doc_code: str) -> ActivePolicyLockRow | None:
    # WHY: 키 컬럼(id, doc_code)을 수정하지 않으므로 key_share=True(PostgreSQL FOR NO KEY UPDATE)로 불필요한 FK 락 차단을 피한다.
    row = (
        await session.execute(
            select(Policy.id, Policy.current_version)
            .where(Policy.doc_code == doc_code, Policy.current_version.is_not(None))
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    if row is None or row.current_version is None:
        return None
    return ActivePolicyLockRow(
        id=row.id,
        current_version=int(row.current_version),
    )


async def try_insert_initial_policy(
    session: AsyncSession,
    *,
    policy_id: UUID,
    doc_code: str,
    actor_user_id: UUID,
) -> UUID | None:
    # WHY: 동시 최초 생성 시 SAVEPOINT 없이 투기적 삽입 경합 패자를 0건 반환으로 판정해 409를 돌려준다.
    stmt = (
        pg_insert(Policy)
        .values(
            id=policy_id,
            doc_code=doc_code,
            latest_version=1,
            current_version=1,
            created_by_user_id=actor_user_id,
            updated_by_user_id=actor_user_id,
        )
        .on_conflict_do_nothing(index_elements=[Policy.doc_code])
        .returning(Policy.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def insert_policy_revision(
    session: AsyncSession,
    *,
    revision_id: UUID,
    policy_id: UUID,
    version: int,
    title: str,
    content_md: str,
    effective_date: date,
    actor_user_id: UUID,
) -> PolicyRevision:
    inserted = (
        await session.execute(
            insert(PolicyRevision)
            .values(
                id=revision_id,
                policy_id=policy_id,
                version=version,
                title=title,
                content_md=content_md,
                effective_date=effective_date,
                created_by_user_id=actor_user_id,
            )
            .returning(PolicyRevision)
        )
    ).scalar_one_or_none()
    if inserted is None:
        raise RuntimeError("Expected RETURNING row from INSERT")
    return inserted


async def deactivate_policy_header(
    session: AsyncSession,
    *,
    policy_id: UUID,
    actor_user_id: UUID,
) -> None:
    await session.execute(
        update(Policy)
        .where(Policy.id == policy_id)
        .values(
            current_version=None,
            updated_by_user_id=actor_user_id,
            updated_at=func.now(),
        )
    )
