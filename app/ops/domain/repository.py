from __future__ import annotations

import logging
import uuid
from datetime import UTC
from typing import Any, Literal

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.domain.models import BoardPost, ChatAuditLog, DomainOutbox, PolicyDoc
from app.ops.domain.schemas import (
    ChatHistoryItem,
    PolicyCreateRequest,
    PolicyResponse,
    PostCategory,
    PostCreateRequest,
    PostResponse,
    PostUpdateRequest,
)
from app.shared.config import today_kst
from app.shared.content import compute_content_hash, format_board_post_content
from app.shared.enums import OpType, OutboxStatus, SourceType
from app.shared.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    EventMetadata,
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.logging import trace_id_var

logger = logging.getLogger(__name__)

DEFAULT_LIST_LIMIT = 500


class RepositoryNotFoundError(Exception):
    """대상 도메인 엔티티가 없거나 이미 삭제·비활성 상태일 때 발생한다."""


class OptimisticLockConflictError(Exception):
    """낙관적 버전 잠금 또는 개정판 고유 제약이 충돌할 때 발생한다."""


# ---------------------------------------------------------------------------
# Outbox helpers
# ---------------------------------------------------------------------------


def _resolve_trace_id() -> str:
    current = (trace_id_var.get() or "").strip()
    return current[:64] if current else uuid.uuid4().hex


def _precheck_body_size(body: str) -> None:
    """DB 트랜잭션이나 락을 잡기 전에 200 KiB UTF-8을 초과하는 본문을 사전 차단한다."""
    body_bytes = len(body.encode("utf-8"))
    if body_bytes > MAX_EVENT_PAYLOAD_BYTES:
        raise EventPayloadTooLargeError(body_bytes, MAX_EVENT_PAYLOAD_BYTES)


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


async def _insert_domain_outbox(session: AsyncSession, event: KnowledgeSyncEvent) -> None:
    """200 KiB UTF-8 크기 제한을 검증한 뒤 `ops.domain_outbox`에 이벤트를 삽입한다."""
    occurred_at_utc = (
        event.occurred_at.astimezone(UTC)
        if event.occurred_at.tzinfo is not None
        else event.occurred_at.replace(tzinfo=UTC)
    )
    normalized_event = event.model_copy(update={"occurred_at": occurred_at_utc})
    serialize_event_checked(normalized_event)
    payload_dict = (
        normalized_event.payload.model_dump(mode="json")
        if normalized_event.payload is not None
        else None
    )
    await session.execute(
        insert(DomainOutbox).values(
            event_id=normalized_event.event_id,
            source_type=normalized_event.source_type,
            source_key=normalized_event.source_key,
            source_record_id=normalized_event.source_record_id,
            source_version=normalized_event.source_version,
            op_type=normalized_event.op_type,
            routing_key=normalized_event.routing_key,
            trace_id=normalized_event.trace_id,
            payload_json=payload_dict,
            content_hash=normalized_event.content_hash,
            status=OutboxStatus.PENDING,
            created_at=occurred_at_utc,
        )
    )


# ---------------------------------------------------------------------------
# Board posts
# ---------------------------------------------------------------------------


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
    _precheck_body_size(payload.content)
    canonical = format_board_post_content(
        title=payload.title,
        department=payload.department,
        category=payload.category,
        content=payload.content,
    )
    content_hash = compute_content_hash(canonical)
    trace_id = _resolve_trace_id()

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
        await _insert_domain_outbox(session, event)

    return PostResponse.model_validate(inserted)


async def update_post(
    session: AsyncSession,
    post_id: int,
    payload: PostUpdateRequest,
) -> PostResponse:
    _precheck_body_size(payload.content)
    trace_id = _resolve_trace_id()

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
        await _insert_domain_outbox(session, event)

    return PostResponse.model_validate(updated)


async def delete_post(session: AsyncSession, post_id: int) -> None:
    """게시글을 소프트 삭제하고 같은 트랜잭션 안에서 비동기 DELETE 이벤트를 적재한다."""
    trace_id = _resolve_trace_id()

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
        await _insert_domain_outbox(session, event)


# ---------------------------------------------------------------------------
# Policy documents
# ---------------------------------------------------------------------------


async def list_active_policies(
    session: AsyncSession,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[PolicyResponse]:
    capped_limit = max(1, limit)
    stmt = (
        select(PolicyDoc)
        .where(PolicyDoc.is_active.is_(True))
        .order_by(PolicyDoc.doc_code.asc())
        .limit(capped_limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    if len(rows) >= capped_limit:
        logger.warning(
            "활성 규정 목록 조회가 안전 상한(%d건)에 도달함",
            capped_limit,
            extra={"event": "policies_list_limit_reached", "limit": capped_limit},
        )
    return [PolicyResponse.model_validate(row) for row in rows]


async def create_or_revise_policy(
    session: AsyncSession,
    payload: PolicyCreateRequest,
) -> PolicyResponse:
    """advisory lock으로 직렬화해 신규 규정을 등록하거나 기존 doc_code를 원자적으로 개정한다."""
    _precheck_body_size(payload.content_md)
    content_hash = compute_content_hash(payload.content_md)
    effective = payload.effective_date or today_kst()
    trace_id = _resolve_trace_id()

    try:
        async with session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('policy_docs:' || :doc_code))"),
                {"doc_code": payload.doc_code},
            )
            max_version = (
                await session.execute(
                    select(func.coalesce(func.max(PolicyDoc.version), 0)).where(
                        PolicyDoc.doc_code == payload.doc_code
                    )
                )
            ).scalar_one()
            next_version = int(max_version) + 1

            await session.execute(
                update(PolicyDoc)
                .where(PolicyDoc.doc_code == payload.doc_code, PolicyDoc.is_active.is_(True))
                .values(is_active=False)
            )

            inserted = (
                await session.execute(
                    insert(PolicyDoc)
                    .values(
                        doc_code=payload.doc_code,
                        title=payload.title,
                        version=next_version,
                        content_md=payload.content_md,
                        effective_date=effective,
                        is_active=True,
                    )
                    .returning(PolicyDoc)
                )
            ).scalar_one_or_none()
            if inserted is None:
                raise RuntimeError("Expected RETURNING row from INSERT")

            event = KnowledgeSyncEvent(
                source_type=SourceType.POLICY_DOC,
                source_key=inserted.doc_code,
                source_record_id=int(inserted.id),
                source_version=int(inserted.version),
                op_type=OpType.UPSERT,
                op_rank=0,
                content_hash=content_hash,
                trace_id=trace_id,
                payload=EventPayload(
                    title=inserted.title,
                    body=inserted.content_md,
                    metadata=EventMetadata(
                        doc_code=inserted.doc_code,
                        effective_date=str(inserted.effective_date),
                    ),
                ),
            )
            await _insert_domain_outbox(session, event)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise OptimisticLockConflictError(
                f"Concurrent policy revision conflict for doc_code '{payload.doc_code}'."
            ) from exc
        raise

    return PolicyResponse.model_validate(inserted)


async def delete_policy(session: AsyncSession, doc_code: str) -> None:
    """활성 규정을 비활성화하고 같은 트랜잭션 안에서 비동기 DELETE 이벤트를 적재한다."""
    trace_id = _resolve_trace_id()

    async with session.begin():
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('policy_docs:' || :doc_code))"),
            {"doc_code": doc_code},
        )
        deactivated = (
            await session.execute(
                update(PolicyDoc)
                .where(PolicyDoc.doc_code == doc_code, PolicyDoc.is_active.is_(True))
                .values(is_active=False)
                .returning(PolicyDoc.id, PolicyDoc.version)
            )
        ).one_or_none()
        if deactivated is None:
            raise RepositoryNotFoundError(f"Active policy '{doc_code}' not found.")

        event = KnowledgeSyncEvent(
            source_type=SourceType.POLICY_DOC,
            source_key=doc_code,
            source_record_id=int(deactivated.id),
            source_version=int(deactivated.version),
            op_type=OpType.DELETE,
            op_rank=1,
            content_hash=None,
            trace_id=trace_id,
            payload=None,
        )
        await _insert_domain_outbox(session, event)


# ---------------------------------------------------------------------------
# Outbox summary & chat audit log
# ---------------------------------------------------------------------------


async def get_ops_outbox_summary(session: AsyncSession) -> dict[str, int]:
    """knowledge 스키마에 접근하지 않고 `ops.domain_outbox` 적체 건수만 집계한다."""
    rows = (
        await session.execute(
            select(DomainOutbox.status, func.count().label("cnt"))
            .where(
                DomainOutbox.status.in_(
                    (OutboxStatus.PENDING, OutboxStatus.PUBLISHING, OutboxStatus.DEAD_LETTER)
                )
            )
            .group_by(DomainOutbox.status)
        )
    ).all()
    counts = {str(row.status): int(row.cnt) for row in rows}
    return {
        "outbox_pending": counts.get(OutboxStatus.PENDING, 0),
        "outbox_publishing": counts.get(OutboxStatus.PUBLISHING, 0),
        "outbox_dead_letter": counts.get(OutboxStatus.DEAD_LETTER, 0),
    }


async def insert_chat_audit_log(
    session: AsyncSession,
    *,
    thread_id: str,
    turn_id: str,
    user_id: str,
    role: Literal["user", "assistant"],
    content: str,
    route: str | None = None,
    trace_id: str | None = None,
    sources_json: list[dict[str, Any]] | None = None,
    latency_ms: int | None = None,
) -> None:
    """`ops.chat_audit_logs`에 append-only 감사 행을 멱등하게 기록한다."""
    normalized_turn_id = uuid.UUID(str(turn_id))
    stmt = (
        pg_insert(ChatAuditLog)
        .values(
            thread_id=thread_id,
            turn_id=normalized_turn_id,
            user_id=user_id,
            role=role,
            content=content,
            route=route,
            trace_id=trace_id[:64] if trace_id else None,
            sources_json=list(sources_json or []),
            latency_ms=latency_ms,
        )
        .on_conflict_do_nothing(index_elements=["thread_id", "turn_id", "role"])
    )
    async with session.begin():
        await session.execute(stmt)


async def get_chat_thread_owner(session: AsyncSession, thread_id: str) -> str | None:
    """`ops.chat_audit_logs`에서 `thread_id`의 최초 소유자 `user_id`를 반환한다(없으면 None)."""
    owner = (
        await session.execute(
            select(ChatAuditLog.user_id)
            .where(ChatAuditLog.thread_id == thread_id)
            .order_by(ChatAuditLog.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(owner) if owner is not None else None


async def get_latest_pending_turn_id(session: AsyncSession, thread_id: str) -> str | None:
    """`thread_id`의 가장 최근 `user` turn_id를 반환한다(HITL `/resume` 감사 로그 매칭용 폴백)."""
    turn_id = (
        await session.execute(
            select(ChatAuditLog.turn_id)
            .where(ChatAuditLog.thread_id == thread_id, ChatAuditLog.role == "user")
            .order_by(ChatAuditLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(turn_id) if turn_id is not None else None


async def list_chat_history(
    session: AsyncSession,
    thread_id: str,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[ChatHistoryItem]:
    """`thread_id`의 최근 대화 감사 이력(최대 `limit`건)을 시간순(`ASC`)으로 반환한다."""
    capped_limit = max(1, limit)
    rows = list(
        (
            await session.execute(
                select(ChatAuditLog)
                .where(ChatAuditLog.thread_id == thread_id)
                .order_by(ChatAuditLog.created_at.desc(), ChatAuditLog.id.desc())
                .limit(capped_limit)
            )
        )
        .scalars()
        .all()
    )
    if len(rows) >= capped_limit:
        logger.warning(
            "대화 감사 이력 조회가 안전 상한(%d건)에 도달해 최근 이력만 반환함 (thread_id=%s)",
            capped_limit,
            thread_id,
            extra={"event": "chat_history_limit_reached", "limit": capped_limit},
        )
    rows.reverse()

    return [
        ChatHistoryItem(
            turn_id=str(row.turn_id),
            role=row.role,  # type: ignore[arg-type]
            content=row.content,
            route=row.route,
            trace_id=row.trace_id,
            sources_json=list(row.sources_json) if isinstance(row.sources_json, list) else [],
            latency_ms=row.latency_ms,
            created_at=row.created_at,
        )
        for row in rows
    ]
