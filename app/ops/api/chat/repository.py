from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.api.chat.models import ChatAuditLog, ChatThread

logger = logging.getLogger(__name__)

# 무제한 전체 조회를 막기 위한 내부 안전 상한
DEFAULT_LIST_LIMIT = 500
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
    thread_id: str,
    user_id: str,
    title: str,
) -> bool:
    normalized_title = normalize_chat_thread_title(title, fallback=thread_id)
    insert_stmt = pg_insert(ChatThread).values(
        thread_id=thread_id,
        user_id=user_id,
        title=normalized_title,
    )
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[ChatThread.thread_id],
        set_={"updated_at": func.greatest(ChatThread.updated_at, func.now())},
        where=ChatThread.user_id == insert_stmt.excluded.user_id,
    ).returning(ChatThread.user_id)
    owner = (await session.execute(stmt)).scalar_one_or_none()
    return owner is not None


async def touch_chat_thread(
    session: AsyncSession,
    *,
    thread_id: str,
    user_id: str,
) -> bool:
    stmt = (
        update(ChatThread)
        .where(ChatThread.thread_id == thread_id, ChatThread.user_id == user_id)
        .values(updated_at=func.greatest(ChatThread.updated_at, func.now()))
        .returning(ChatThread.thread_id)
    )
    touched_id = (await session.execute(stmt)).scalar_one_or_none()
    return touched_id is not None


async def list_chat_threads(
    session: AsyncSession,
    *,
    user_id: str,
    limit: int = DEFAULT_THREAD_LIST_LIMIT,
) -> list[ChatThread]:
    capped_limit = max(1, min(limit, MAX_THREAD_LIST_LIMIT))
    return list(
        (
            await session.execute(
                select(ChatThread)
                .where(ChatThread.user_id == user_id)
                .order_by(ChatThread.updated_at.desc(), ChatThread.thread_id.desc())
                .limit(capped_limit)
            )
        )
        .scalars()
        .all()
    )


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
    await session.execute(stmt)


async def get_chat_thread_owner(session: AsyncSession, thread_id: str) -> str | None:
    owner = (
        await session.execute(select(ChatThread.user_id).where(ChatThread.thread_id == thread_id))
    ).scalar_one_or_none()
    if owner is not None:
        return str(owner)
    # WHY: DB FK가 없으므로 마스터 행이 없는 고아 감사 로그 선점(IDOR)을 폴백 조회로 차단한다.
    audit_owner = (
        await session.execute(
            select(ChatAuditLog.user_id)
            .where(ChatAuditLog.thread_id == thread_id)
            .order_by(ChatAuditLog.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(audit_owner) if audit_owner is not None else None


async def get_latest_pending_turn_id(session: AsyncSession, thread_id: str) -> str | None:
    # HITL /resume 시 체크포인트에 turn_id가 없을 때 감사 로그 매칭용 폴백으로 사용한다.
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
) -> list[ChatAuditLog]:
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
            extra={"event": "chat_history_limit_reached", "limit": capped_limit, "thread_id": thread_id},
        )
    rows.reverse()
    return rows
