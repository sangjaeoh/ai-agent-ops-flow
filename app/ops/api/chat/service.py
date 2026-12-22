from __future__ import annotations

import uuid

from fastapi import status
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from app.ops.api.chat.guards import (
    assert_thread_ownership_if_known,
    extract_pending_interrupt,
    get_thread_snapshot,
    has_checkpointer,
    normalize_turn_uuid,
    resolve_chat_trace_id,
    snapshot_exists,
)
from app.ops.api.chat.models import ChatAuditLog
from app.ops.api.chat.repository import (
    get_chat_thread_owner,
    get_latest_pending_turn_id,
    insert_chat_audit_log,
    list_chat_history,
)
from app.ops.api.chat.schemas import (
    ChatHistoryItem,
    ChatHistoryResponse,
    ChatResumeRequest,
    ChatStreamRequest,
)
from app.ops.api.chat.sse import create_sse_stream_response
from app.ops.api.core.runtime import OpsRuntime
from app.ops.api.infra.locks import release_lock_bounded
from app.shared.http.errors import ApiError


def _to_chat_history_item(row: ChatAuditLog) -> ChatHistoryItem:
    return ChatHistoryItem(
        turn_id=str(row.turn_id),
        role=row.role,  # type: ignore[arg-type]
        content=row.content,
        route=row.route,
        trace_id=row.trace_id,
        sources_json=list(row.sources_json) if isinstance(row.sources_json, list) else [],
        latency_ms=row.latency_ms,
        created_at=row.created_at,
    )


class ChatService:
    def __init__(self, runtime: OpsRuntime) -> None:
        self._runtime = runtime

    async def start_stream(
        self,
        payload: ChatStreamRequest,
        *,
        user_id: str,
    ) -> StreamingResponse:
        thread_id = payload.thread_id or str(uuid.uuid4())
        thread_lock = self._runtime.require_thread_lock()
        graph = self._runtime.require_graph()
        obs = self._runtime.require_observability()
        ops_session_factory = self._runtime.ops_session_factory

        # 분산 락 획득 전에 단명 DB 세션으로 스레드 소유권을 먼저 검증한다.
        if payload.thread_id is not None:
            pre_snapshot = await get_thread_snapshot(graph, thread_id) if has_checkpointer(graph) else None
            pre_audit_owner: str | None = None
            if ops_session_factory is not None:
                async with ops_session_factory() as session:
                    pre_audit_owner = await get_chat_thread_owner(session, thread_id)
            assert_thread_ownership_if_known(
                pre_snapshot,
                pre_audit_owner,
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

        turn_id = str(uuid.uuid4())
        trace_id = resolve_chat_trace_id(obs)
        human_msg = HumanMessage(content=payload.message)

        try:
            locked_snapshot = await get_thread_snapshot(graph, thread_id) if has_checkpointer(graph) else None
            locked_audit_owner: str | None = None
            if ops_session_factory is not None:
                async with ops_session_factory() as session:
                    locked_audit_owner = await get_chat_thread_owner(session, thread_id)
            assert_thread_ownership_if_known(
                locked_snapshot,
                locked_audit_owner,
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

            if ops_session_factory is not None:
                async with ops_session_factory() as session, session.begin():
                    await insert_chat_audit_log(
                        session,
                        thread_id=thread_id,
                        turn_id=turn_id,
                        user_id=user_id,
                        role="user",
                        content=payload.message,
                        route=None,
                        trace_id=trace_id,
                        sources_json=[],
                        latency_ms=None,
                    )

            return await create_sse_stream_response(
                runtime=self._runtime,
                thread_id=thread_id,
                user_id=user_id,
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
        user_id: str,
    ) -> StreamingResponse:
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
        pre_audit_owner: str | None = None
        if ops_session_factory is not None:
            async with ops_session_factory() as session:
                pre_audit_owner = await get_chat_thread_owner(session, payload.thread_id)
        if pre_audit_owner is not None and pre_audit_owner != user_id:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=f"Thread '{payload.thread_id}' belongs to another user.",
            )

        pre_snapshot = await get_thread_snapshot(graph, payload.thread_id)
        if not snapshot_exists(pre_snapshot):
            if pre_audit_owner is not None:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=f"Thread '{payload.thread_id}' has no pending approval.",
                )
            raise ApiError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="not_found",
                detail=f"Thread '{payload.thread_id}' was not found.",
            )

        assert_thread_ownership_if_known(
            pre_snapshot,
            pre_audit_owner,
            thread_id=payload.thread_id,
            user_id=user_id,
        )

        lease = await thread_lock.try_acquire(payload.thread_id)
        if lease is None:
            raise ApiError(
                status_code=status.HTTP_409_CONFLICT,
                code="thread_locked",
                detail=f"Thread '{payload.thread_id}' already has an active request.",
            )

        try:
            # 멀티 레플리카 중복 실행을 막기 위해 분산 락 안에서 상태를 다시 조회한다.
            locked_snapshot = await get_thread_snapshot(graph, payload.thread_id)
            pending = extract_pending_interrupt(locked_snapshot)
            if pending is None:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=f"Thread '{payload.thread_id}' has no pending approval.",
                )

            expected_approval_id = str(pending.get("approval_id") or "")
            if expected_approval_id != payload.approval_id:
                raise ApiError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="hitl_state_conflict",
                    detail=f"Approval ID does not match the pending approval for thread '{payload.thread_id}'.",
                )

            snap_values = getattr(locked_snapshot, "values", None) or {}
            initial_iterations = int(snap_values.get("iteration_count") or 0)
            initial_sources = [dict(item) for item in (snap_values.get("sources") or []) if isinstance(item, dict)]
            raw_turn_id = str(snap_values.get("turn_id") or "").strip()
            if not raw_turn_id and ops_session_factory is not None:
                async with ops_session_factory() as session:
                    raw_turn_id = await get_latest_pending_turn_id(session, payload.thread_id) or ""
            resume_turn_id = normalize_turn_uuid(raw_turn_id)
            trace_id = resolve_chat_trace_id(obs)

            return await create_sse_stream_response(
                runtime=self._runtime,
                thread_id=payload.thread_id,
                user_id=user_id,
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

    async def get_history(self, thread_id: str, *, user_id: str) -> ChatHistoryResponse:
        ops_session_factory = self._runtime.require_ops_session_factory()
        graph = self._runtime.require_graph()

        # langgraph_pool 스냅샷 조회 전에 감사 로그 소유자만 먼저 읽고 DB 세션을 반환한다.
        async with ops_session_factory() as session:
            audit_owner = await get_chat_thread_owner(session, thread_id)

        snapshot = await get_thread_snapshot(graph, thread_id) if has_checkpointer(graph) else None
        snap_exists = snapshot_exists(snapshot)

        if audit_owner is None and not snap_exists:
            raise ApiError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="not_found",
                detail=f"Thread '{thread_id}' was not found.",
            )

        assert_thread_ownership_if_known(
            snapshot,
            audit_owner,
            thread_id=thread_id,
            user_id=user_id,
        )

        async with ops_session_factory() as session:
            rows = await list_chat_history(session, thread_id)
        items = [_to_chat_history_item(row) for row in rows]
        return ChatHistoryResponse(thread_id=thread_id, items=items)
