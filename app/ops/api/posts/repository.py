from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.domain.models import Department
from app.ops.api.posts.models import BoardPost

_SET_READ_SNAPSHOT_SQL = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


@dataclass(frozen=True, slots=True)
class DepartmentRef:
    id: UUID
    dept_code: str
    name: str


@dataclass(frozen=True, slots=True)
class PostWithDepartmentRow:
    id: UUID
    title: str
    content: str
    category: str
    dept_code: str
    department_name: str
    version: int
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ActivePostSnapshot:
    id: UUID
    version: int
    department_id: UUID
    dept_code: str
    department_name: str


@dataclass(frozen=True, slots=True)
class DeletedPostRow:
    id: UUID
    version: int


async def configure_posts_read_snapshot(session: AsyncSession) -> None:
    await session.execute(_SET_READ_SNAPSHOT_SQL)


async def fetch_active_department_by_code(session: AsyncSession, dept_code: str) -> DepartmentRef | None:
    row = (
        await session.execute(
            select(Department.id, Department.dept_code, Department.name).where(
                Department.dept_code == dept_code,
                Department.is_active.is_(True),
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return DepartmentRef(id=row.id, dept_code=str(row.dept_code), name=str(row.name))


async def count_active_posts(
    session: AsyncSession,
    *,
    category: str | None = None,
) -> int:
    stmt = select(func.count()).select_from(BoardPost).where(BoardPost.deleted_at.is_(None))
    if category is not None:
        stmt = stmt.where(BoardPost.category == category)
    return int((await session.execute(stmt)).scalar_one())


async def fetch_active_posts(
    session: AsyncSession,
    *,
    category: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[PostWithDepartmentRow]:
    stmt = (
        select(
            BoardPost.id,
            BoardPost.title,
            BoardPost.content,
            BoardPost.category,
            Department.dept_code,
            Department.name.label("department_name"),
            BoardPost.version,
            BoardPost.deleted_at,
            BoardPost.created_at,
            BoardPost.updated_at,
        )
        .join(Department, Department.id == BoardPost.department_id)
        .where(BoardPost.deleted_at.is_(None))
    )
    if category is not None:
        stmt = stmt.where(BoardPost.category == category)
    stmt = stmt.order_by(BoardPost.id.desc()).offset(max(0, offset)).limit(limit)
    rows = (await session.execute(stmt)).all()
    return [
        PostWithDepartmentRow(
            id=row.id,
            title=str(row.title),
            content=str(row.content),
            category=str(row.category),
            dept_code=str(row.dept_code),
            department_name=str(row.department_name),
            version=int(row.version),
            deleted_at=row.deleted_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
        for row in rows
    ]


async def fetch_active_post_detail(session: AsyncSession, post_id: UUID) -> PostWithDepartmentRow | None:
    row = (
        await session.execute(
            select(
                BoardPost.id,
                BoardPost.title,
                BoardPost.content,
                BoardPost.category,
                Department.dept_code,
                Department.name.label("department_name"),
                BoardPost.version,
                BoardPost.deleted_at,
                BoardPost.created_at,
                BoardPost.updated_at,
            )
            .join(Department, Department.id == BoardPost.department_id)
            .where(BoardPost.id == post_id, BoardPost.deleted_at.is_(None))
        )
    ).one_or_none()
    if row is None:
        return None
    return PostWithDepartmentRow(
        id=row.id,
        title=str(row.title),
        content=str(row.content),
        category=str(row.category),
        dept_code=str(row.dept_code),
        department_name=str(row.department_name),
        version=int(row.version),
        deleted_at=row.deleted_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def insert_post(
    session: AsyncSession,
    *,
    post_id: UUID,
    title: str,
    content: str,
    category: str,
    department_id: UUID,
    actor_user_id: UUID,
) -> BoardPost:
    inserted = (
        await session.execute(
            insert(BoardPost)
            .values(
                id=post_id,
                title=title,
                content=content,
                category=category,
                department_id=department_id,
                version=1,
                deleted_at=None,
                created_by_user_id=actor_user_id,
                updated_by_user_id=actor_user_id,
            )
            .returning(BoardPost)
        )
    ).scalar_one_or_none()
    if inserted is None:
        raise RuntimeError("Expected RETURNING row from INSERT")
    return inserted


async def fetch_active_post(session: AsyncSession, post_id: UUID) -> ActivePostSnapshot | None:
    row = (
        await session.execute(
            select(
                BoardPost.id,
                BoardPost.version,
                BoardPost.department_id,
                Department.dept_code,
                Department.name.label("department_name"),
            )
            .join(Department, Department.id == BoardPost.department_id)
            .where(BoardPost.id == post_id, BoardPost.deleted_at.is_(None))
        )
    ).one_or_none()
    if row is None:
        return None
    return ActivePostSnapshot(
        id=row.id,
        version=int(row.version),
        department_id=row.department_id,
        dept_code=str(row.dept_code),
        department_name=str(row.department_name),
    )


async def exists_active_post(session: AsyncSession, post_id: UUID) -> bool:
    found_id = (
        await session.execute(select(BoardPost.id).where(BoardPost.id == post_id, BoardPost.deleted_at.is_(None)))
    ).scalar_one_or_none()
    return found_id is not None


async def update_post_row(
    session: AsyncSession,
    *,
    post_id: UUID,
    expected_version: int,
    title: str,
    content: str,
    category: str,
    department_id: UUID,
    actor_user_id: UUID,
) -> BoardPost | None:
    return (
        await session.execute(
            update(BoardPost)
            .where(
                BoardPost.id == post_id,
                BoardPost.deleted_at.is_(None),
                BoardPost.version == expected_version,
            )
            .values(
                title=title,
                content=content,
                category=category,
                department_id=department_id,
                version=BoardPost.version + 1,
                updated_by_user_id=actor_user_id,
                updated_at=func.now(),
            )
            .returning(BoardPost)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def soft_delete_post(
    session: AsyncSession,
    *,
    post_id: UUID,
    actor_user_id: UUID,
) -> DeletedPostRow | None:
    deleted = (
        await session.execute(
            update(BoardPost)
            .where(BoardPost.id == post_id, BoardPost.deleted_at.is_(None))
            .values(
                deleted_at=func.now(),
                updated_by_user_id=actor_user_id,
                updated_at=func.now(),
            )
            .returning(BoardPost.id, BoardPost.version)
        )
    ).one_or_none()
    if deleted is None:
        return None
    return DeletedPostRow(id=deleted.id, version=int(deleted.version))
