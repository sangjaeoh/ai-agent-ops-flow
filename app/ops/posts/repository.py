from __future__ import annotations

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.core.errors import OptimisticLockConflictError, RepositoryNotFoundError
from app.ops.core.outbox import insert_domain_outbox, precheck_body_size, resolve_trace_id
from app.ops.posts.models import BoardPost
from app.ops.posts.schemas import (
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
    """`BOARD_POST` 생성·수정 트랜잭션에서 공유하는 표준 UPSERT 동기화 이벤트를 조립한다."""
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
    stmt = select(BoardPost).where(BoardPost.is_deleted.is_(False))
    if category is not None:
        stmt = stmt.where(BoardPost.category == category)
    stmt = stmt.order_by(BoardPost.id.desc()).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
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
        inserted = (
            await session.execute(
                insert(BoardPost)
                .values(
                    title=payload.title,
                    content=payload.content,
                    category=payload.category,
                    department=payload.department,
                    version=1,
                    is_deleted=False,
                )
                .returning(BoardPost)
            )
        ).scalar_one_or_none()
        if inserted is None:
            raise RuntimeError("Expected RETURNING row from INSERT")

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
        existing = (
            await session.execute(
                select(BoardPost.id, BoardPost.version, BoardPost.department)
                .where(BoardPost.id == post_id, BoardPost.is_deleted.is_(False))
                .with_for_update()
            )
        ).one_or_none()
        if existing is None:
            raise RepositoryNotFoundError(f"Board post {post_id} not found.")
        if int(existing.version) != payload.version:
            raise OptimisticLockConflictError(
                f"Version conflict for post {post_id}: expected {existing.version}, got {payload.version}."
            )

        department = payload.department if payload.department is not None else str(existing.department)
        canonical = format_board_post_content(
            title=payload.title,
            department=department,
            category=payload.category,
            content=payload.content,
        )
        content_hash = compute_content_hash(canonical)

        updated = (
            await session.execute(
                update(BoardPost)
                .where(
                    BoardPost.id == post_id,
                    BoardPost.is_deleted.is_(False),
                    BoardPost.version == payload.version,
                )
                .values(
                    title=payload.title,
                    content=payload.content,
                    category=payload.category,
                    department=department,
                    version=BoardPost.version + 1,
                    updated_at=func.now(),
                )
                .returning(BoardPost)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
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
    """게시글을 소프트 삭제하고 같은 트랜잭션 안에서 비동기 DELETE 이벤트를 적재한다."""
    trace_id = resolve_trace_id()

    async with session.begin():
        deleted = (
            await session.execute(
                update(BoardPost)
                .where(BoardPost.id == post_id, BoardPost.is_deleted.is_(False))
                .values(is_deleted=True, updated_at=func.now())
                .returning(BoardPost.id, BoardPost.version)
            )
        ).one_or_none()
        if deleted is None:
            raise RepositoryNotFoundError(f"Board post {post_id} not found.")

        event = KnowledgeSyncEvent(
            source_type=SourceType.BOARD_POST,
            source_key=str(deleted.id),
            source_record_id=int(deleted.id),
            source_version=int(deleted.version),
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await insert_domain_outbox(session, event)
