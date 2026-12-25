from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.chat.models import ChatAuditLog, ChatThread
from app.shared.contracts.ids import new_uuidv7

logger = logging.getLogger(__name__)

DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
CHAT_THREAD_TITLE_MAX_CHARS = 120
DEFAULT_THREAD_LIST_LIMIT = 20
MAX_THREAD_LIST_LIMIT = 100
DEFAULT_CHAT_THREAD_TITLE = "새 대화"


def normalize_chat_thread_title(raw_text: str, *, fallback: str) -> str:
    normalized = " ".join(raw_text.split())[:CHAT_THREAD_TITLE_MAX_CHARS].strip()
    if normalized:
        return normalized
    normalized_fallback = " ".join(fallback.split())[:CHAT_THREAD_TITLE_MAX_CHARS].strip()
    if normalized_fallback:
        return normalized_fallback
    return DEFAULT_CHAT_THREAD_TITLE


async def upsert_chat_thread(
    session: AsyncSession,
    *,
    thread_id: UUID,
    user_id: UUID,
    title: str,
) -> bool:
    normalized_title = normalize_chat_thread_title(title, fallback=str(thread_id))
    insert_stmt = pg_insert(ChatThread).values(
        id=thread_id,
        user_id=user_id,
        title=normalized_title,
    )
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[ChatThread.id],
        set_={"updated_at": func.greatest(ChatThread.updated_at, func.now())},
        where=ChatThread.user_id == insert_stmt.excluded.user_id,
    ).returning(ChatThread.user_id)
    owner = (await session.execute(stmt)).scalar_one_or_none()
    return owner is not None


async def touch_chat_thread(
    session: AsyncSession,
    *,
    thread_id: UUID,
    user_id: UUID,
) -> bool:
    stmt = (
        update(ChatThread)
        .where(ChatThread.id == thread_id, ChatThread.user_id == user_id)
        .values(updated_at=func.greatest(ChatThread.updated_at, func.now()))
        .returning(ChatThread.id)
    )
    touched_id = (await session.execute(stmt)).scalar_one_or_none()
    return touched_id is not None


async def list_chat_threads(
    session: AsyncSession,
    *,
    user_id: UUID,
    limit: int = DEFAULT_THREAD_LIST_LIMIT,
    cursor: tuple[datetime, UUID] | None = None,
) -> tuple[list[ChatThread], bool]:
    capped_limit = max(1, min(limit, MAX_THREAD_LIST_LIMIT))
    stmt = select(ChatThread).where(ChatThread.user_id == user_id)
    if cursor is not None:
        cursor_ts, cursor_id = cursor
        stmt = stmt.where(tuple_(ChatThread.updated_at, ChatThread.id) < tuple_(cursor_ts, cursor_id))
    stmt = stmt.order_by(ChatThread.updated_at.desc(), ChatThread.id.desc()).limit(capped_limit + 1)
    rows = list((await session.execute(stmt)).scalars().all())
    has_more = len(rows) > capped_limit
    return rows[:capped_limit], has_more


async def insert_chat_audit_log(
    session: AsyncSession,
    *,
    thread_id: UUID,
    turn_id: UUID,
    user_id: UUID,
    role: Literal["user", "assistant"],
    content: str,
    trace_id: str | None = None,
    sources_json: list[dict[str, Any]] | None = None,
    latency_ms: int | None = None,
) -> None:
    stmt = (
        pg_insert(ChatAuditLog)
        .values(
            id=new_uuidv7(),
            thread_id=thread_id,
            turn_id=turn_id,
            user_id=user_id,
            role=role,
            content=content,
            trace_id=trace_id[:64] if trace_id else None,
            sources_json=list(sources_json or []),
            latency_ms=latency_ms,
        )
        .on_conflict_do_nothing(index_elements=["thread_id", "turn_id", "role"])
    )
    await session.execute(stmt)


async def get_chat_thread_owner(session: AsyncSession, thread_id: UUID) -> UUID | None:
    return (await session.execute(select(ChatThread.user_id).where(ChatThread.id == thread_id))).scalar_one_or_none()


async def get_latest_pending_turn_id(session: AsyncSession, thread_id: UUID) -> UUID | None:
    # HITL /resume 시 체크포인트에 turn_id가 없을 때 감사 로그 매칭용 폴백으로 사용한다.
    return (
        await session.execute(
            select(ChatAuditLog.turn_id)
            .where(ChatAuditLog.thread_id == thread_id, ChatAuditLog.role == "user")
            .order_by(ChatAuditLog.created_at.desc(), ChatAuditLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def list_chat_history(
    session: AsyncSession,
    thread_id: UUID,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
    cursor: tuple[datetime, UUID] | None = None,
) -> tuple[list[ChatAuditLog], ChatAuditLog | None, bool]:
    capped_limit = max(1, min(limit, MAX_LIST_LIMIT))
    stmt = select(ChatAuditLog).where(ChatAuditLog.thread_id == thread_id)
    if cursor is not None:
        cursor_ts, cursor_id = cursor
        stmt = stmt.where(tuple_(ChatAuditLog.created_at, ChatAuditLog.id) < tuple_(cursor_ts, cursor_id))
    stmt = stmt.order_by(ChatAuditLog.created_at.desc(), ChatAuditLog.id.desc()).limit(capped_limit + 1)
    fetched = list((await session.execute(stmt)).scalars().all())
    has_more = len(fetched) > capped_limit
    desc_page_rows = fetched[:capped_limit]
    # WHY: 메모리 오름차순·role 타이브레이킹 재정렬 이전의 SQL DESC 마지막 행을 커서 기준점으로 고정해 경계 중복을 막는다.
    cursor_anchor = desc_page_rows[-1] if has_more and desc_page_rows else None
    chronological_rows = sorted(
        desc_page_rows,
        key=lambda row: (row.created_at, 0 if row.role == "user" else 1, row.id),
    )
    return chronological_rows, cursor_anchor, has_more
