from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.core.errors import OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.api.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.api.posts.models import BoardPost
from app.ops.api.posts.repository import (
    fetch_active_posts,
    insert_post,
    lock_active_post,
    soft_delete_post,
    update_post_row,
)
from app.ops.api.posts.schemas import (
    PostCategory,
    PostCreateRequest,
    PostResponse,
    PostUpdateRequest,
)
from app.shared.contracts.content import compute_content_hash, format_board_post_content
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent


def _build_board_post_upsert_event(
    post: BoardPost,
    *,
    content_hash: str,
    trace_id: str,
) -> KnowledgeSyncEvent:
    return KnowledgeSyncEvent(
        source_type=SourceType.BOARD_POST,
        source_key=str(post.id),
        source_record_id=int(post.id),
        source_version=int(post.version),
        op_type=OpType.UPSERT,
        op_rank=0,
        content_hash=content_hash,
        trace_id=trace_id,
        payload=EventPayload(
            title=post.title,
            body=post.content,
            metadata=EventMetadata(
                department=post.department,
                category=post.category,
                seed_key=post.seed_key,
            ),
        ),
    )


async def list_posts(
    session: AsyncSession,
    *,
    category: PostCategory | None = None,
    limit: int = 20,
) -> list[PostResponse]:
    rows = await fetch_active_posts(session, category=category, limit=limit)
    return [PostResponse.model_validate(row) for row in rows]


async def create_post(session: AsyncSession, payload: PostCreateRequest) -> PostResponse:
    precheck_body_size(payload.content)
    canonical = format_board_post_content(
        title=payload.title,
        department=payload.department,
        category=payload.category,
        content=payload.content,
    )
    content_hash = compute_content_hash(canonical)
    trace_id = resolve_trace_id()

    async with session.begin():
        inserted = await insert_post(
            session,
            title=payload.title,
            content=payload.content,
            category=payload.category,
            department=payload.department,
        )
        event = _build_board_post_upsert_event(
            inserted,
            content_hash=content_hash,
            trace_id=trace_id,
        )
        await insert_domain_outbox(session, event)

    return PostResponse.model_validate(inserted)


async def update_post(
    session: AsyncSession,
    post_id: int,
    payload: PostUpdateRequest,
) -> PostResponse:
    precheck_body_size(payload.content)
    trace_id = resolve_trace_id()

    async with session.begin():
        existing = await lock_active_post(session, post_id)
        if existing is None:
            raise RepositoryNotFoundError(f"Board post {post_id} not found.")
        if existing.version != payload.version:
            raise OptimisticLockConflictError(
                f"Version conflict for post {post_id}: expected {existing.version}, got {payload.version}."
            )

        department = payload.department if payload.department is not None else existing.department
        canonical = format_board_post_content(
            title=payload.title,
            department=department,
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
            department=department,
        )
        if updated is None:
            raise OptimisticLockConflictError(f"Concurrent update conflict for post {post_id}.")

        event = _build_board_post_upsert_event(
            updated,
            content_hash=content_hash,
            trace_id=trace_id,
        )
        await insert_domain_outbox(session, event)

    return PostResponse.model_validate(updated)


async def delete_post(session: AsyncSession, post_id: int) -> None:
    trace_id = resolve_trace_id()

    async with session.begin():
        deleted = await soft_delete_post(session, post_id)
        if deleted is None:
            raise RepositoryNotFoundError(f"Board post {post_id} not found.")

        event = KnowledgeSyncEvent(
            source_type=SourceType.BOARD_POST,
            source_key=str(deleted.id),
            source_record_id=deleted.id,
            source_version=deleted.version,
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await insert_domain_outbox(session, event)
