from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import AnyMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from langgraph.types import interrupt
from pydantic import ValidationError

from app.ops.agent.state import (
    AgentContext,
    AgentState,
    dedupe_sources,
    get_context,
    get_last_ai_turn_message,
)
from app.ops.agent.tools import (
    EMPLOYEE_PROFILE_TOOL_NAME,
    SEARCH_TOOL_NAME,
    SEND_WEBHOOK_TOOL_NAME,
    bind_tool_context,
    normalize_tool_output_to_text,
    split_tool_calls,
)
from app.ops.observability import observed_span

logger = logging.getLogger(__name__)

_MAX_ITERATIONS_WRITE_SKIP_TEXT = (
    "MAX_ITERATIONS_REACHED: 반복 상한에 도달해 추가 쓰기 작업은 "
    "보류되었습니다. 필요하면 새 요청으로 다시 확인해 주세요."
)
_REJECTED_FOLLOWUP_WRITE_TEXT = (
    "REJECTED_BY_USER: 이전 쓰기 요청이 사용자에 의해 거절되어 후속 쓰기 작업도 함께 취소되었습니다."
)


@dataclass(frozen=True, slots=True)
class _ReadToolExecutionOutcome:
    message: ToolMessage
    sources: list[dict[str, Any]]
    is_error: bool
    latency_ms: int
    error_code: str | None = None
    error_type: str | None = None
    status_message: str | None = None
    is_pre_dispatch_error: bool = False


def make_approval_id(thread_id: str, tool_call_id: str) -> str:
    """HITL 승인과 Webhook 멱등성 키에 공통으로 쓰는 결정적 SHA-256 식별자를 생성한다."""
    digest = hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()[:16]
    return f"{thread_id}:{digest}"


def _sanitize_write_display_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(args)
    if tool_name == SEND_WEBHOOK_TOOL_NAME:
        cleaned.pop("idempotency_key", None)
    return cleaned


def _build_skipped_write_messages(skipped_calls: Sequence[dict[str, Any]], content: str) -> list[ToolMessage]:
    return [
        ToolMessage(
            content=content,
            tool_call_id=str(skipped.get("id", "")),
            name=str(skipped.get("name", "")),
        )
        for skipped in skipped_calls
    ]


def _build_write_failure_message(
    *,
    tool_name: str,
    tool_call_id: str,
    detail: str,
    approval_id: str | None = None,
) -> ToolMessage:
    payload: dict[str, Any] = {
        "status": "failed",
        "error_code": "FAILED_NO_RETRY",
        "tool_name": tool_name,
    }
    if approval_id is not None:
        payload["approval_id"] = approval_id
    payload["detail"] = detail
    return ToolMessage(
        content=json.dumps(payload, ensure_ascii=False),
        tool_call_id=tool_call_id,
        name=tool_name,
        status="error",
    )


async def _run_read_tool_invocation(
    *,
    tool: BaseTool | None,
    tool_name: str,
    tool_call_id: str,
    invoke_args: dict[str, Any],
) -> _ReadToolExecutionOutcome:
    """MCP 읽기 도구와 하이브리드 RAG 검색 도구가 공유하는 단일 실행 경로."""
    started = time.perf_counter()
    if tool is None:
        latency_ms = int((time.perf_counter() - started) * 1000)
        detail = f"Tool '{tool_name}' is not available."
        return _ReadToolExecutionOutcome(
            message=ToolMessage(
                content=json.dumps(
                    {
                        "error_code": "tool_not_found",
                        "tool_name": tool_name,
                        "message": detail,
                    },
                    ensure_ascii=False,
                ),
                tool_call_id=tool_call_id,
                name=tool_name,
                status="error",
            ),
            sources=[],
            is_error=True,
            latency_ms=latency_ms,
            error_code="tool_not_found",
            status_message=detail,
            is_pre_dispatch_error=True,
        )

    try:
        result = await tool.ainvoke(
            {
                "name": tool_name,
                "args": invoke_args,
                "id": tool_call_id,
                "type": "tool_call",
            }
        )
    except Exception as exc:  # noqa: BLE001
        latency_ms = int((time.perf_counter() - started) * 1000)
        logger.warning(
            "읽기 도구 '%s' 실행 중 예기치 않은 오류 발생: %s",
            tool_name,
            exc,
            extra={"event": "read_tool_error", "tool_name": tool_name},
        )
        return _ReadToolExecutionOutcome(
            message=ToolMessage(
                content=json.dumps(
                    {
                        "error_code": "tool_execution_error",
                        "tool_name": tool_name,
                        "message": f"Tool '{tool_name}' failed: {type(exc).__name__}",
                    },
                    ensure_ascii=False,
                ),
                tool_call_id=tool_call_id,
                name=tool_name,
                status="error",
            ),
            sources=[],
            is_error=True,
            latency_ms=latency_ms,
            error_code="tool_execution_error",
            error_type=type(exc).__name__,
            status_message=f"Tool '{tool_name}' raised {type(exc).__name__}: {exc}",
            is_pre_dispatch_error=isinstance(exc, ValidationError),
        )

    latency_ms = int((time.perf_counter() - started) * 1000)
    extracted_sources: list[dict[str, Any]] = []
    if isinstance(result, ToolMessage):
        artifact = getattr(result, "artifact", None)
        if isinstance(artifact, dict) and isinstance(artifact.get("items"), list):
            extracted_sources.extend(artifact["items"])
        content_str = normalize_tool_output_to_text(result.content)
        status_val = getattr(result, "status", "success")
        is_error = status_val == "error"
        msg = ToolMessage(
            content=content_str,
            tool_call_id=tool_call_id,
            name=tool_name,
            status=status_val,
        )
    else:
        is_error = False
        msg = ToolMessage(
            content=normalize_tool_output_to_text(result),
            tool_call_id=tool_call_id,
            name=tool_name,
        )

    return _ReadToolExecutionOutcome(
        message=msg,
        sources=extracted_sources,
        is_error=is_error,
        latency_ms=latency_ms,
        status_message=f"Read tool '{tool_name}' returned error" if is_error else None,
    )


def _record_rag_pre_dispatch_error(
    *,
    mode: str,
    error_code: str,
    status_message: str,
    latency_ms: int,
    error_type: str | None = None,
) -> None:
    """`RetrievalClient.search()` 진입 전에 차단된 RAG 오류(`tool_not_found`/`ValidationError`)만 스팬에 기록한다."""
    with observed_span(name="hybrid_rag_search", as_type="retriever") as span:
        meta: dict[str, Any] = {
            "mode": str(mode),
            "signal": "ERROR",
            "abstained": True,
            "source_count": 0,
            "is_error": True,
            "error_code": error_code,
            "latency_ms": latency_ms,
        }
        if error_type:
            meta["error_type"] = error_type
        span.set_error(metadata=meta, status_message=status_message)


async def _invoke_observed_read_tool(
    *,
    tool: BaseTool | None,
    tool_name: str,
    tool_call_id: str,
    invoke_args: dict[str, Any],
) -> tuple[ToolMessage, list[dict[str, Any]]]:
    with observed_span(name="mcp_read_tool", as_type="tool") as span:
        outcome = await _run_read_tool_invocation(
            tool=tool,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            invoke_args=invoke_args,
        )
        meta: dict[str, Any] = {
            "tool_name": tool_name,
            "tool_kind": "read",
            "is_error": outcome.is_error,
            "latency_ms": outcome.latency_ms,
        }
        if outcome.error_code is not None:
            meta["error_code"] = outcome.error_code
        if outcome.error_type is not None:
            meta["error_type"] = outcome.error_type
        if outcome.is_error:
            span.set_error(metadata=meta, status_message=outcome.status_message)
        else:
            span.set_result(metadata=meta)
        return outcome.message, outcome.sources


async def _run_observed_write_decision(
    *,
    tool: BaseTool | None,
    tool_name: str,
    tool_call_id: str,
    approval_id: str,
    hitl_decision: Literal["approved", "rejected"],
    display_args: dict[str, Any],
    user_id: str,
) -> ToolMessage | None:
    with observed_span(name="mcp_write_tool", as_type="tool") as span:
        if hitl_decision == "rejected":
            span.set_result(
                metadata={
                    "tool_name": tool_name,
                    "tool_kind": "write",
                    "approval_id": approval_id,
                    "hitl_decision": "rejected",
                    "is_error": False,
                    "latency_ms": span.elapsed_ms,
                },
                output={"hitl_decision": "rejected", "approval_id": approval_id},
            )
            return None

        if tool is None:
            detail = f"Write tool '{tool_name}' is not available."
            span.set_error(
                metadata={
                    "tool_name": tool_name,
                    "tool_kind": "write",
                    "approval_id": approval_id,
                    "hitl_decision": "approved",
                    "is_error": True,
                    "error_code": "FAILED_NO_RETRY",
                    "latency_ms": span.elapsed_ms,
                },
                status_message=detail,
            )
            return _build_write_failure_message(
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                detail=detail,
            )

        with bind_tool_context(user_id=user_id, idempotency_key=approval_id):
            try:
                result = await tool.ainvoke(
                    {
                        "name": tool_name,
                        "args": display_args,
                        "id": tool_call_id,
                        "type": "tool_call",
                    }
                )
            except Exception as exc:  # noqa: BLE001
                span.set_error(
                    metadata={
                        "tool_name": tool_name,
                        "tool_kind": "write",
                        "approval_id": approval_id,
                        "hitl_decision": "approved",
                        "is_error": True,
                        "error_code": "FAILED_NO_RETRY",
                        "error_type": type(exc).__name__,
                        "latency_ms": span.elapsed_ms,
                    },
                    status_message=f"Approved write tool '{tool_name}' failed: {type(exc).__name__}: {exc}",
                )
                logger.warning(
                    "승인된 쓰기 도구 '%s' 실행 실패 (재시도 안 함): %s",
                    tool_name,
                    exc,
                    extra={"event": "write_tool_failed", "tool_name": tool_name, "approval_id": approval_id},
                )
                return _build_write_failure_message(
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    approval_id=approval_id,
                    detail=f"Write tool execution failed: {type(exc).__name__}",
                )

        content_str = (
            normalize_tool_output_to_text(result.content)
            if isinstance(result, ToolMessage)
            else normalize_tool_output_to_text(result)
        )
        status_val = getattr(result, "status", "success") if isinstance(result, ToolMessage) else "success"
        if status_val == "error" and "FAILED_NO_RETRY" not in content_str:
            content_str = f"FAILED_NO_RETRY: {content_str}"
        is_error = status_val == "error"
        meta = {
            "tool_name": tool_name,
            "tool_kind": "write",
            "approval_id": approval_id,
            "hitl_decision": "approved",
            "is_error": is_error,
            "latency_ms": span.elapsed_ms,
        }
        output = {"hitl_decision": "approved", "approval_id": approval_id, "is_error": is_error}
        if is_error:
            span.set_error(
                metadata=meta,
                output=output,
                status_message=f"Write tool '{tool_name}' returned error",
            )
        else:
            span.set_result(metadata=meta, output=output)

        return ToolMessage(
            content=content_str,
            tool_call_id=tool_call_id,
            name=tool_name,
            status=status_val,
        )


class ToolExecutionNodes:
    """읽기·RAG 실행 노드, 단건 HITL 쓰기 승인 노드, 조건부 라우터를 묶는 노드 집합."""

    def __init__(self, *, tool_provider: Callable[[], Awaitable[list[BaseTool]]]) -> None:
        self._tool_provider = tool_provider

    async def _execute_single_read_call(
        self,
        call: dict[str, Any],
        *,
        tools_by_name: dict[str, BaseTool],
        search_mode: Any,
    ) -> tuple[ToolMessage, list[dict[str, Any]]]:
        tool_name = str(call.get("name", ""))
        tool_call_id = str(call.get("id", ""))
        invoke_args = {} if tool_name == EMPLOYEE_PROFILE_TOOL_NAME else dict(call.get("args") or {})
        tool = tools_by_name.get(tool_name)

        if tool_name != SEARCH_TOOL_NAME:
            return await _invoke_observed_read_tool(
                tool=tool,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                invoke_args=invoke_args,
            )

        outcome = await _run_read_tool_invocation(
            tool=tool,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            invoke_args=invoke_args,
        )
        if outcome.is_pre_dispatch_error and outcome.error_code is not None:
            _record_rag_pre_dispatch_error(
                mode=str(search_mode),
                error_code=outcome.error_code,
                error_type=outcome.error_type,
                status_message=outcome.status_message or f"Tool '{tool_name}' failed.",
                latency_ms=outcome.latency_ms,
            )
        return outcome.message, outcome.sources

    async def execute_read_tools(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        ctx = get_context(runtime)
        turn_messages = list(state.get("turn_messages") or [])
        last_ai = get_last_ai_turn_message(turn_messages)
        tool_calls = list(getattr(last_ai, "tool_calls", None) or []) if last_ai is not None else []
        read_calls, write_calls = split_tool_calls(tool_calls)

        tools_by_name = {t.name: t for t in await self._tool_provider()}
        new_tool_messages: list[AnyMessage] = []
        new_sources: list[dict[str, Any]] = []

        # 읽기 경로에서는 idempotency_key를 빈 문자열로 초기화해 쓰기 키 누수를 차단한다.
        if read_calls:
            with bind_tool_context(
                user_id=ctx.user_id,
                search_mode=ctx.search_mode,
                idempotency_key="",
            ):
                results = await asyncio.gather(
                    *(
                        self._execute_single_read_call(
                            call,
                            tools_by_name=tools_by_name,
                            search_mode=ctx.search_mode,
                        )
                        for call in read_calls
                    )
                )
            for tool_msg, observed_sources in results:
                new_tool_messages.append(tool_msg)
                new_sources.extend(observed_sources)

        merged_sources = dedupe_sources(list(state.get("sources") or []), new_sources)
        new_iteration = int(state.get("iteration_count") or 0) + 1
        pending_writes = list(write_calls)

        if pending_writes and new_iteration >= ctx.max_iterations:
            new_tool_messages.extend(_build_skipped_write_messages(pending_writes, _MAX_ITERATIONS_WRITE_SKIP_TEXT))
            pending_writes = []

        return {
            "turn_messages": [*turn_messages, *new_tool_messages],
            "sources": merged_sources,
            "pending_write_calls": pending_writes,
            "iteration_count": new_iteration,
        }

    def route_after_read_tools(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["execute_write_tool", "agent_reasoner"]:
        ctx = get_context(runtime)
        if state.get("pending_write_calls") and int(state.get("iteration_count") or 0) < ctx.max_iterations:
            return "execute_write_tool"
        return "agent_reasoner"

    @staticmethod
    def _resolve_pending_write_queue(state: AgentState, turn_messages: Sequence[AnyMessage]) -> list[dict[str, Any]]:
        queue = list(state.get("pending_write_calls") or [])
        if queue:
            return queue
        last_ai = get_last_ai_turn_message(turn_messages)
        tool_calls = list(getattr(last_ai, "tool_calls", None) or []) if last_ai is not None else []
        _read_calls, fallback_queue = split_tool_calls(tool_calls)
        return fallback_queue

    @staticmethod
    def _parse_resume_payload(resume_payload: Any) -> tuple[str, str]:
        if isinstance(resume_payload, dict):
            decision = str(resume_payload.get("decision", "")).strip().lower()
            comment = str(resume_payload.get("comment") or "").strip()
            return decision, comment
        return str(resume_payload).strip().lower(), ""

    async def _handle_rejected_write(
        self,
        *,
        ctx: AgentContext,
        turn_messages: list[AnyMessage],
        tool_name: str,
        tool_call_id: str,
        approval_id: str,
        display_args: dict[str, Any],
        remaining_calls: list[dict[str, Any]],
        comment: str,
        new_iteration: int,
    ) -> dict[str, Any]:
        await _run_observed_write_decision(
            tool=None,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            approval_id=approval_id,
            hitl_decision="rejected",
            display_args=display_args,
            user_id=ctx.user_id,
        )
        reason_suffix = f" (사유: {comment})" if comment else ""
        rejected_messages: list[AnyMessage] = [
            ToolMessage(
                content=(
                    f"REJECTED_BY_USER: 사용자가 '{tool_name}' 실행을 거절했습니다{reason_suffix}. "
                    "동일한 알림/쓰기 도구를 재시도하지 말고 종료하세요."
                ),
                tool_call_id=tool_call_id,
                name=tool_name,
            ),
            # 같은 AIMessage의 남은 쓰기 호출에도 REJECTED_BY_USER ToolMessage를 채워
            # tool_call_id 짝이 어긋나 LLM 400 오류가 나지 않게 유지한다.
            *_build_skipped_write_messages(remaining_calls, _REJECTED_FOLLOWUP_WRITE_TEXT),
        ]
        return {
            "turn_messages": [*turn_messages, *rejected_messages],
            "pending_write_calls": [],
            "iteration_count": new_iteration,
            "stop_reason": "hitl_rejected",
        }

    async def _handle_approved_write(
        self,
        *,
        ctx: AgentContext,
        turn_messages: list[AnyMessage],
        tool_name: str,
        tool_call_id: str,
        approval_id: str,
        display_args: dict[str, Any],
        remaining_calls: list[dict[str, Any]],
        new_iteration: int,
    ) -> dict[str, Any]:
        # 승인 확정 직후 결정적 SHA-256 멱등성 키를 바인딩해 쓰기 도구 1건을 실행한다.
        tools_by_name = {t.name: t for t in await self._tool_provider()}
        tool_msg = await _run_observed_write_decision(
            tool=tools_by_name.get(tool_name),
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            approval_id=approval_id,
            hitl_decision="approved",
            display_args=display_args,
            user_id=ctx.user_id,
        )
        if tool_msg is None:
            raise RuntimeError("Expected ToolMessage from tool execution")

        appended_messages: list[AnyMessage] = [tool_msg]
        if remaining_calls and new_iteration >= ctx.max_iterations:
            appended_messages.extend(_build_skipped_write_messages(remaining_calls, _MAX_ITERATIONS_WRITE_SKIP_TEXT))
            remaining_calls = []

        return {
            "turn_messages": [*turn_messages, *appended_messages],
            "pending_write_calls": remaining_calls,
            "iteration_count": new_iteration,
        }

    async def execute_write_tool(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        ctx = get_context(runtime)
        turn_messages = list(state.get("turn_messages") or [])
        queue = self._resolve_pending_write_queue(state, turn_messages)
        if not queue:
            return {"pending_write_calls": []}

        # 쓰기 호출 1건만 꺼내며 interrupt() 전에는 부작용을 일으키지 않는다.
        current_call = dict(queue[0])
        remaining_calls = [dict(c) for c in queue[1:]]

        tool_name = str(current_call.get("name", ""))
        tool_call_id = str(current_call.get("id", ""))
        display_args = _sanitize_write_display_args(tool_name, dict(current_call.get("args") or {}))
        approval_id = make_approval_id(ctx.thread_id, tool_call_id)

        resume_payload = interrupt(
            {
                "thread_id": ctx.thread_id,
                "approval_id": approval_id,
                "tool_name": tool_name,
                "arguments": display_args,
                "remaining_writes": len(remaining_calls),
            }
        )

        decision_raw, comment_raw = self._parse_resume_payload(resume_payload)
        new_iteration = int(state.get("iteration_count") or 0) + 1

        if decision_raw not in ("approve", "approved"):
            return await self._handle_rejected_write(
                ctx=ctx,
                turn_messages=turn_messages,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                approval_id=approval_id,
                display_args=display_args,
                remaining_calls=remaining_calls,
                comment=comment_raw,
                new_iteration=new_iteration,
            )

        return await self._handle_approved_write(
            ctx=ctx,
            turn_messages=turn_messages,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            approval_id=approval_id,
            display_args=display_args,
            remaining_calls=remaining_calls,
            new_iteration=new_iteration,
        )

    def route_after_write_tool(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["execute_write_tool", "agent_reasoner"]:
        ctx = get_context(runtime)
        if state.get("stop_reason") == "hitl_rejected":
            return "agent_reasoner"
        if state.get("pending_write_calls") and int(state.get("iteration_count") or 0) < ctx.max_iterations:
            return "execute_write_tool"
        return "agent_reasoner"
