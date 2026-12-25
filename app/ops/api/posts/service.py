from __future__ import annotations

from typing import cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.core.errors import InvalidDepartmentError, OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.api.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.api.domain.identity import CurrentUser
from app.ops.api.posts.models import BoardPost
from app.ops.api.posts.repository import (
    PostWithDepartmentRow,
    configure_posts_read_snapshot,
    count_active_posts,
    exists_active_post,
    fetch_active_department_by_code,
    fetch_active_post,
    fetch_active_post_detail,
    fetch_active_posts,
    insert_post,
    soft_delete_post,
    update_post_row,
)
from app.ops.api.posts.schemas import (
    PostCategory,
    PostCreateRequest,
    PostPageResponse,
    PostResponse,
    PostUpdateRequest,
)
from app.shared.contracts.content import compute_content_hash, format_board_post_content
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.contracts.ids import new_uuidv7
from app.shared.http.schemas import DEFAULT_PAGE_SIZE, compute_page_meta


def _to_post_response(row: PostWithDepartmentRow) -> PostResponse:
    return PostResponse(
        id=row.id,
        title=row.title,
        content=row.content,
        category=cast(PostCategory, row.category),
        dept_code=row.dept_code,
        department_name=row.department_name,
        version=row.version,
        deleted_at=row.deleted_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _build_post_response(
    post: BoardPost,
    *,
    dept_code: str,
    department_name: str,
) -> PostResponse:
    return PostResponse(
        id=post.id,
        title=post.title,
        content=post.content,
        category=cast(PostCategory, post.category),
        dept_code=dept_code,
        department_name=department_name,
        version=int(post.version),
        deleted_at=post.deleted_at,
        created_at=post.created_at,
        updated_at=post.updated_at,
    )


def _build_board_post_upsert_event(
    post: BoardPost,
    *,
    dept_code: str,
    department_name: str,
    content_hash: str,
    trace_id: str,
) -> KnowledgeSyncEvent:
    return KnowledgeSyncEvent(
        source_type=SourceType.BOARD_POST,
        source_key=str(post.id),
        source_version=int(post.version),
        op_type=OpType.UPSERT,
        op_rank=0,
        content_hash=content_hash,
        trace_id=trace_id,
        payload=EventPayload(
            title=post.title,
            body=post.content,
            metadata=EventMetadata(
                dept_code=dept_code,
                department_name=department_name,
                category=post.category,
            ),
        ),
    )


async def list_posts(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    category: PostCategory | None = None,
    page: int = 1,
    size: int = DEFAULT_PAGE_SIZE,
) -> PostPageResponse:
    offset = (page - 1) * size
    async with session_factory() as session, session.begin():
        await configure_posts_read_snapshot(session)
        total_items = await count_active_posts(session, category=category)
        if total_items == 0 or offset >= total_items:
            rows: list[PostWithDepartmentRow] = []
        else:
            rows = await fetch_active_posts(session, category=category, limit=size, offset=offset)
    total_pages, has_next, has_prev = compute_page_meta(page=page, size=size, total_items=total_items)
    return PostPageResponse(
        items=[_to_post_response(row) for row in rows],
        page=page,
        size=size,
        total_items=total_items,
        total_pages=total_pages,
        has_next=has_next,
        has_prev=has_prev,
    )


async def get_post(
    session_factory: async_sessionmaker[AsyncSession],
    post_id: UUID,
) -> PostResponse:
    async with session_factory() as session:
        row = await fetch_active_post_detail(session, post_id)
    if row is None:
        raise RepositoryNotFoundError(f"Board post {post_id} not found.")
    return _to_post_response(row)


async def create_post(
    session_factory: async_sessionmaker[AsyncSession],
    payload: PostCreateRequest,
    *,
    actor: CurrentUser,
) -> PostResponse:
    precheck_body_size(payload.content)
    trace_id = resolve_trace_id()
    post_id = new_uuidv7()

    async with session_factory() as session, session.begin():
        dept = await fetch_active_department_by_code(session, payload.dept_code)
        if dept is None:
            raise InvalidDepartmentError(f"Active department '{payload.dept_code}' not found.")

        canonical = format_board_post_content(
            title=payload.title,
            department=dept.name,
            category=payload.category,
            content=payload.content,
        )
        content_hash = compute_content_hash(canonical)

        inserted = await insert_post(
            session,
            post_id=post_id,
            title=payload.title,
            content=payload.content,
            category=payload.category,
            department_id=dept.id,
            actor_user_id=actor.id,
        )
        event = _build_board_post_upsert_event(
            inserted,
            dept_code=dept.dept_code,
            department_name=dept.name,
            content_hash=content_hash,
            trace_id=trace_id,
        )
        await insert_domain_outbox(session, event)

    return _build_post_response(inserted, dept_code=dept.dept_code, department_name=dept.name)


async def update_post(
    session_factory: async_sessionmaker[AsyncSession],
    post_id: UUID,
    payload: PostUpdateRequest,
    *,
    actor: CurrentUser,
) -> PostResponse:
    precheck_body_size(payload.content)
    trace_id = resolve_trace_id()

    async with session_factory() as session, session.begin():
        existing = await fetch_active_post(session, post_id)
        if existing is None:
            raise RepositoryNotFoundError(f"Board post {post_id} not found.")
        if existing.version != payload.version:
            raise OptimisticLockConflictError(
                f"Version conflict for post {post_id}: expected {existing.version}, got {payload.version}."
            )

        if payload.dept_code is not None:
            dept = await fetch_active_department_by_code(session, payload.dept_code)
            if dept is None:
                raise InvalidDepartmentError(f"Active department '{payload.dept_code}' not found.")
            target_dept_id = dept.id
            target_dept_code = dept.dept_code
            target_dept_name = dept.name
        else:
            target_dept_id = existing.department_id
            target_dept_code = existing.dept_code
            target_dept_name = existing.department_name

        canonical = format_board_post_content(
            title=payload.title,
            department=target_dept_name,
            category=payload.category,
            content=payload.content,
        )
        content_hash = compute_content_hash(canonical)

        updated = await update_post_row(
            session,
            post_id=post_id,
            expected_version=payload.version,
            title=payload.title,
            content=payload.content,
            category=payload.category,
            department_id=target_dept_id,
            actor_user_id=actor.id,
        )
        if updated is None:
            if not await exists_active_post(session, post_id):
                raise RepositoryNotFoundError(f"Board post {post_id} not found.")
            raise OptimisticLockConflictError(f"Concurrent update conflict for post {post_id}.")

        event = _build_board_post_upsert_event(
            updated,
            dept_code=target_dept_code,
            department_name=target_dept_name,
            content_hash=content_hash,
            trace_id=trace_id,
        )
        await insert_domain_outbox(session, event)

    return _build_post_response(updated, dept_code=target_dept_code, department_name=target_dept_name)


async def delete_post(
    session_factory: async_sessionmaker[AsyncSession],
    post_id: UUID,
    *,
    actor: CurrentUser,
) -> None:
    trace_id = resolve_trace_id()

    async with session_factory() as session, session.begin():
        deleted = await soft_delete_post(session, post_id=post_id, actor_user_id=actor.id)
        if deleted is None:
            raise RepositoryNotFoundError(f"Board post {post_id} not found.")

        event = KnowledgeSyncEvent(
            source_type=SourceType.BOARD_POST,
            source_key=str(deleted.id),
            source_version=deleted.version,
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await insert_domain_outbox(session, event)
