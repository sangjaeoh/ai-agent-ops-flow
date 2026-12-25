from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast
from uuid import UUID

from fastapi import status
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.chat.guards import (
    assert_thread_ownership_if_known,
    extract_pending_interrupt,
    get_thread_snapshot,
    has_checkpointer,
    normalize_turn_uuid,
    resolve_chat_trace_id,
    snapshot_exists,
)
from app.ops.api.chat.models import ChatAuditLog, ChatThread
from app.ops.api.chat.repository import (
    get_chat_thread_owner,
    get_latest_pending_turn_id,
    insert_chat_audit_log,
    list_chat_history,
    list_chat_threads,
    normalize_chat_thread_title,
    upsert_chat_thread,
)
from app.ops.api.chat.schemas import (
    DEFAULT_HISTORY_LIST_LIMIT,
    DEFAULT_THREAD_LIST_LIMIT,
    AuditSourceSnapshot,
    ChatHistoryItem,
    ChatHistoryResponse,
    ChatResumeRequest,
    ChatStreamRequest,
    ChatThreadItem,
    ChatThreadListResponse,
)
from app.ops.api.chat.sse import create_sse_stream_response
from app.ops.api.core.cursor import (
    decode_timestamp_uuid_cursor,
    derive_cursor_signing_key,
    encode_timestamp_uuid_cursor,
)
from app.ops.api.core.runtime import OpsRuntime
from app.ops.api.domain.identity import CurrentUser
from app.ops.api.infra.locks import release_lock_bounded
from app.shared.contracts.ids import new_uuidv7
from app.shared.http.errors import ApiError


def _to_chat_history_item(row: ChatAuditLog) -> ChatHistoryItem:
    raw_sources = row.sources_json if isinstance(row.sources_json, list) else []
    snapshots = [AuditSourceSnapshot.model_validate(item) for item in raw_sources if isinstance(item, dict)]
    return ChatHistoryItem(
        turn_id=str(row.turn_id),
        role=cast(Literal["user", "assistant"], row.role),
        content=row.content,
        trace_id=row.trace_id,
        sources_json=snapshots,
        latency_ms=row.latency_ms,
        created_at=row.created_at,
    )


def _to_chat_thread_item(row: ChatThread) -> ChatThreadItem:
    return ChatThreadItem(
        thread_id=str(row.id),
        title=row.title,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _extract_human_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return " ".join(parts)
    return ""


def _extract_snapshot_thread_title(snap_values: Mapping[str, Any], *, fallback: str) -> str:
    raw_messages = snap_values.get("messages")
    if isinstance(raw_messages, list):
        for msg in raw_messages:
            if isinstance(msg, HumanMessage):
                extracted = _extract_human_message_text(msg.content)
                if extracted.strip():
                    return normalize_chat_thread_title(extracted, fallback=fallback)
    return normalize_chat_thread_title("", fallback=fallback)


async def _fetch_thread_owner(
    ops_session_factory: async_sessionmaker[AsyncSession] | None,
    thread_id: UUID,
) -> str | None:
    if ops_session_factory is None:
        return None
    async with ops_session_factory() as session:
        owner = await get_chat_thread_owner(session, thread_id)
        return str(owner) if owner is not None else None


async def _persist_user_turn(
    ops_session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    thread_id: UUID,
    turn_id: UUID,
    user_id: UUID,
    message: str,
    trace_id: str,
) -> None:
    if ops_session_factory is None:
        return
    async with ops_session_factory() as session, session.begin():
        # INVARIANT: sse.py의 touch_chat_thread와 동일한 테이블 락 순서(chat_threads -> chat_audit_logs)를 고정한다.
        owned = await upsert_chat_thread(
            session,
            thread_id=thread_id,
            user_id=user_id,
            title=message,
        )
        if not owned:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=f"Thread '{thread_id}' belongs to another user.",
            )
        await insert_chat_audit_log(
            session,
            thread_id=thread_id,
            turn_id=turn_id,
            user_id=user_id,
            role="user",
            content=message,
            trace_id=trace_id,
            sources_json=[],
            latency_ms=None,
        )


async def _ensure_resume_thread(
    ops_session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    thread_id: UUID,
    user_id: UUID,
    snap_values: Mapping[str, Any],
) -> None:
    if ops_session_factory is None:
        return
    thread_title = _extract_snapshot_thread_title(snap_values, fallback=str(thread_id))
    async with ops_session_factory() as session, session.begin():
        owned = await upsert_chat_thread(
            session,
            thread_id=thread_id,
            user_id=user_id,
            title=thread_title,
        )
        if not owned:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=f"Thread '{thread_id}' belongs to another user.",
            )


class ChatService:
    def __init__(self, runtime: OpsRuntime) -> None:
        self._runtime = runtime

    async def start_stream(
        self,
        payload: ChatStreamRequest,
        *,
        user: CurrentUser,
    ) -> StreamingResponse:
        thread_uuid = payload.thread_id or new_uuidv7()
        thread_id = str(thread_uuid)
        user_id = str(user.id)
        thread_lock = self._runtime.require_thread_lock()
        graph = self._runtime.require_graph()
        obs = self._runtime.require_observability()
        ops_session_factory = self._runtime.ops_session_factory

        # 분산 락 획득 전에 단명 DB 세션으로 스레드 소유권을 먼저 검증한다.
        if payload.thread_id is not None:
            pre_snapshot = await get_thread_snapshot(graph, thread_id)
            pre_thread_owner = await _fetch_thread_owner(ops_session_factory, thread_uuid)
            assert_thread_ownership_if_known(
                pre_snapshot,
                pre_thread_owner,
                thread_id=thread_id,
                user_id=user_id,
            )

        lease = await thread_lock.try_acquire(thread_id)
        if lease is None:
            raise ApiError(
                status_code=status.HTTP_409_CONFLICT,
                code="thread_locked",
                detail=f"Thread '{thread_id}' already has an active request.",
            )

        turn_uuid = new_uuidv7()
        turn_id = str(turn_uuid)
        trace_id = resolve_chat_trace_id(obs)
        human_msg = HumanMessage(content=payload.message)

        try:
            locked_snapshot = await get_thread_snapshot(graph, thread_id)
            locked_thread_owner = await _fetch_thread_owner(ops_session_factory, thread_uuid)
            assert_thread_ownership_if_known(
                locked_snapshot,
                locked_thread_owner,
                thread_id=thread_id,
                user_id=user_id,
            )
            if snapshot_exists(locked_snapshot) and extract_pending_interrupt(locked_snapshot) is not None:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=(
                        f"Thread '{thread_id}' is awaiting HITL approval. "
                        "Submit a decision to POST /api/v1/chat/resume."
                    ),
                )

            await _persist_user_turn(
                ops_session_factory,
                thread_id=thread_uuid,
                turn_id=turn_uuid,
                user_id=user.id,
                message=payload.message,
                trace_id=trace_id,
            )

            return await create_sse_stream_response(
                runtime=self._runtime,
                thread_id=thread_id,
                user_id=user_id,
                user_key=user.user_key,
                emp_code=user.emp_code,
                employment_status=user.employment_status,
                lease=lease,
                graph_input={"messages": [human_msg]},
                span_name="chat_stream",
                turn_id=turn_id,
                trace_id=trace_id,
                ops_session_factory=ops_session_factory,
            )
        except BaseException:
            await release_lock_bounded(thread_lock, lease)
            raise

    async def resume_stream(
        self,
        payload: ChatResumeRequest,
        *,
        user: CurrentUser,
    ) -> StreamingResponse:
        thread_uuid = payload.thread_id
        thread_id = str(thread_uuid)
        user_id = str(user.id)
        thread_lock = self._runtime.require_thread_lock()
        graph = self._runtime.require_graph()
        obs = self._runtime.require_observability()
        ops_session_factory = self._runtime.ops_session_factory

        if not has_checkpointer(graph):
            raise ApiError(
                status_code=status.HTTP_409_CONFLICT,
                code="hitl_state_conflict",
                detail="Checkpointer is not configured for HITL resume.",
            )

        # 존재 여부(404)나 상태 충돌(409)보다 소유권 거부(403)를 먼저 검증해 스레드 열거를 막는다.
        pre_thread_owner = await _fetch_thread_owner(ops_session_factory, thread_uuid)
        if pre_thread_owner is not None and pre_thread_owner != user_id:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=f"Thread '{thread_id}' belongs to another user.",
            )

        pre_snapshot = await get_thread_snapshot(graph, thread_id)
        if not snapshot_exists(pre_snapshot):
            if pre_thread_owner is not None:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=f"Thread '{thread_id}' has no pending approval.",
                )
            raise ApiError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="not_found",
                detail=f"Thread '{thread_id}' was not found.",
            )

        assert_thread_ownership_if_known(
            pre_snapshot,
            pre_thread_owner,
            thread_id=thread_id,
            user_id=user_id,
        )

        lease = await thread_lock.try_acquire(thread_id)
        if lease is None:
            raise ApiError(
                status_code=status.HTTP_409_CONFLICT,
                code="thread_locked",
                detail=f"Thread '{thread_id}' already has an active request.",
            )

        try:
            # 멀티 레플리카 중복 실행을 막기 위해 분산 락 안에서 소유권과 승인 대기 상태를 재검증한다.
            locked_snapshot = await get_thread_snapshot(graph, thread_id)
            locked_thread_owner = await _fetch_thread_owner(ops_session_factory, thread_uuid)
            assert_thread_ownership_if_known(
                locked_snapshot,
                locked_thread_owner,
                thread_id=thread_id,
                user_id=user_id,
            )

            pending = extract_pending_interrupt(locked_snapshot)
            if pending is None:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=f"Thread '{thread_id}' has no pending approval.",
                )

            expected_approval_id = str(pending.get("approval_id") or "")
            if expected_approval_id != payload.approval_id:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=f"Approval ID does not match the pending approval for thread '{thread_id}'.",
                )

            snap_values = getattr(locked_snapshot, "values", None) or {}
            # INVARIANT: 409 상태 충돌 검증 통과 후에만 스레드 마스터를 보정해 무효 요청의 스레드 오염을 막는다.
            await _ensure_resume_thread(
                ops_session_factory,
                thread_id=thread_uuid,
                user_id=user.id,
                snap_values=snap_values,
            )

            initial_iterations = int(snap_values.get("iteration_count") or 0)
            initial_sources = [dict(item) for item in (snap_values.get("sources") or []) if isinstance(item, dict)]
            raw_turn_id = str(snap_values.get("turn_id") or "").strip()
            if not raw_turn_id and ops_session_factory is not None:
                async with ops_session_factory() as session:
                    pending_turn = await get_latest_pending_turn_id(session, thread_uuid)
                    raw_turn_id = str(pending_turn) if pending_turn is not None else ""
            resume_turn_id = normalize_turn_uuid(raw_turn_id)
            trace_id = resolve_chat_trace_id(obs)

            return await create_sse_stream_response(
                runtime=self._runtime,
                thread_id=thread_id,
                user_id=user_id,
                user_key=user.user_key,
                emp_code=user.emp_code,
                employment_status=user.employment_status,
                lease=lease,
                graph_input=Command(
                    resume={
                        "decision": payload.decision,
                        "approval_id": payload.approval_id,
                        "comment": payload.comment,
                    }
                ),
                span_name="chat_resume",
                turn_id=resume_turn_id,
                trace_id=trace_id,
                ops_session_factory=ops_session_factory,
                initial_iterations=initial_iterations,
                initial_sources=initial_sources,
            )
        except BaseException:
            await release_lock_bounded(thread_lock, lease)
            raise

    def _cursor_signing_key(self) -> bytes:
        return derive_cursor_signing_key(
            cursor_signing_secret=self._runtime.settings.cursor_signing_secret,
            internal_api_token=self._runtime.settings.internal_api_token,
        )

    async def list_threads(
        self,
        *,
        user: CurrentUser,
        limit: int = DEFAULT_THREAD_LIST_LIMIT,
        cursor: str | None = None,
    ) -> ChatThreadListResponse:
        ops_session_factory = self._runtime.require_ops_session_factory()
        signing_key = self._cursor_signing_key()
        scope = str(user.id)
        decoded_cursor = (
            decode_timestamp_uuid_cursor(cursor, endpoint="chat_threads", scope=scope, signing_key=signing_key)
            if cursor is not None
            else None
        )
        async with ops_session_factory() as session:
            rows, has_more = await list_chat_threads(session, user_id=user.id, limit=limit, cursor=decoded_cursor)
        items = [_to_chat_thread_item(row) for row in rows]
        next_cursor = (
            encode_timestamp_uuid_cursor(
                endpoint="chat_threads",
                scope=scope,
                ts=rows[-1].updated_at,
                row_id=rows[-1].id,
                signing_key=signing_key,
            )
            if has_more and rows
            else None
        )
        return ChatThreadListResponse(items=items, next_cursor=next_cursor, has_more=has_more)

    async def get_history(
        self,
        thread_id: UUID,
        *,
        user: CurrentUser,
        limit: int = DEFAULT_HISTORY_LIST_LIMIT,
        cursor: str | None = None,
    ) -> ChatHistoryResponse:
        ops_session_factory = self._runtime.require_ops_session_factory()
        graph = self._runtime.require_graph()
        thread_id_str = str(thread_id)
        user_id = str(user.id)

        # langgraph_pool 스냅샷 조회 전에 스레드 소유자만 먼저 읽고 DB 세션을 반환한다.
        async with ops_session_factory() as session:
            owner_uuid = await get_chat_thread_owner(session, thread_id)
            thread_owner = str(owner_uuid) if owner_uuid is not None else None

        snapshot = await get_thread_snapshot(graph, thread_id_str)
        snap_exists = snapshot_exists(snapshot)

        if thread_owner is None and not snap_exists:
            raise ApiError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="not_found",
                detail=f"Thread '{thread_id_str}' was not found.",
            )

        assert_thread_ownership_if_known(
            snapshot,
            thread_owner,
            thread_id=thread_id_str,
            user_id=user_id,
        )

        signing_key = self._cursor_signing_key()
        scope = f"{user_id}:{thread_id_str}"
        decoded_cursor = (
            decode_timestamp_uuid_cursor(cursor, endpoint="chat_history", scope=scope, signing_key=signing_key)
            if cursor is not None
            else None
        )

        async with ops_session_factory() as session:
            rows, cursor_anchor, has_more = await list_chat_history(
                session,
                thread_id,
                limit=limit,
                cursor=decoded_cursor,
            )
        items = [_to_chat_history_item(row) for row in rows]
        next_cursor = (
            encode_timestamp_uuid_cursor(
                endpoint="chat_history",
                scope=scope,
                ts=cursor_anchor.created_at,
                row_id=cursor_anchor.id,
                signing_key=signing_key,
            )
            if cursor_anchor is not None
            else None
        )
        return ChatHistoryResponse(
            thread_id=thread_id_str,
            items=items,
            next_cursor=next_cursor,
            has_more=has_more,
        )
