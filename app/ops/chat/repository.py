from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ops.chat.models import ChatAuditLog
from app.ops.chat.schemas import ChatHistoryItem

logger = logging.getLogger(__name__)

# Unbounded-table safety cap for internal list queries (preserves current REST API contract;
# future cursor-based pagination can replace this bound without schema changes).
DEFAULT_LIST_LIMIT = 500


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
    """`thread_id`의 최근 대화 감사 이력(최대 `limit`건, 기본 `DEFAULT_LIST_LIMIT=500`)을 시간순(`ASC`)으로 반환한다."""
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
