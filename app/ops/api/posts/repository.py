from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.posts.models import BoardPost


@dataclass(frozen=True, slots=True)
class LockedPostRow:
    id: int
    version: int
    department: str


@dataclass(frozen=True, slots=True)
class DeletedPostRow:
    id: int
    version: int


async def fetch_active_posts(
    session: AsyncSession,
    *,
    category: str | None = None,
    limit: int = 20,
) -> list[BoardPost]:
    stmt = select(BoardPost).where(BoardPost.is_deleted.is_(False))
    if category is not None:
        stmt = stmt.where(BoardPost.category == category)
    stmt = stmt.order_by(BoardPost.id.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def insert_post(
    session: AsyncSession,
    *,
    title: str,
    content: str,
    category: str,
    department: str,
) -> BoardPost:
    inserted = (
        await session.execute(
            insert(BoardPost)
            .values(
                title=title,
                content=content,
                category=category,
                department=department,
                version=1,
                is_deleted=False,
            )
            .returning(BoardPost)
        )
    ).scalar_one_or_none()
    if inserted is None:
        raise RuntimeError("Expected RETURNING row from INSERT")
    return inserted


async def lock_active_post(session: AsyncSession, post_id: int) -> LockedPostRow | None:
    row = (
        await session.execute(
            select(BoardPost.id, BoardPost.version, BoardPost.department)
            .where(BoardPost.id == post_id, BoardPost.is_deleted.is_(False))
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        return None
    return LockedPostRow(
        id=int(row.id),
        version=int(row.version),
        department=str(row.department),
    )


async def update_post_row(
    session: AsyncSession,
    *,
    post_id: int,
    expected_version: int,
    title: str,
    content: str,
    category: str,
    department: str,
) -> BoardPost | None:
    return (
        await session.execute(
            update(BoardPost)
            .where(
                BoardPost.id == post_id,
                BoardPost.is_deleted.is_(False),
                BoardPost.version == expected_version,
            )
            .values(
                title=title,
                content=content,
                category=category,
                department=department,
                version=BoardPost.version + 1,
                updated_at=func.now(),
            )
            .returning(BoardPost)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def soft_delete_post(session: AsyncSession, post_id: int) -> DeletedPostRow | None:
    deleted = (
        await session.execute(
            update(BoardPost)
            .where(BoardPost.id == post_id, BoardPost.is_deleted.is_(False))
            .values(is_deleted=True, updated_at=func.now())
            .returning(BoardPost.id, BoardPost.version)
        )
    ).one_or_none()
    if deleted is None:
        return None
    return DeletedPostRow(id=int(deleted.id), version=int(deleted.version))
