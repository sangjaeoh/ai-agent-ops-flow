from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from langchain_core.messages import AnyMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.ops.api.chat.agent.state import (
    AgentContext,
    AgentState,
    dedupe_sources,
    get_context,
    get_last_ai_turn_message,
)
from app.ops.api.chat.agent.tools import (
    EMPLOYEE_PROFILE_TOOL_NAME,
    SEND_WEBHOOK_TOOL_NAME,
    bind_tool_context,
    normalize_tool_output_to_text,
    split_tool_calls,
)
from app.ops.api.domain.identity import EmploymentStatus

logger = logging.getLogger(__name__)

_MAX_ITERATIONS_WRITE_SKIP_TEXT = (
    "MAX_ITERATIONS_REACHED: 반복 상한에 도달해 추가 쓰기 작업은 "
    "보류되었습니다. 필요하면 새 요청으로 다시 확인해 주세요."
)
_REJECTED_FOLLOWUP_WRITE_TEXT = (
    "REJECTED_BY_USER: 이전 쓰기 요청이 사용자에 의해 거절되어 후속 쓰기 작업도 함께 취소되었습니다."
)


def make_approval_id(thread_id: str, tool_call_id: str) -> str:
    digest = hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()[:16]
    return f"{thread_id}:{digest}"


def parse_resume_decision(resume_payload: Any) -> tuple[bool, str]:
    if isinstance(resume_payload, dict):
        decision = str(resume_payload.get("decision", "")).strip().lower()
        comment = str(resume_payload.get("comment") or "").strip()
    else:
        decision = str(resume_payload).strip().lower()
        comment = ""
    return decision in ("approve", "approved"), comment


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


def apply_max_iterations_write_limit(
    pending_writes: Sequence[dict[str, Any]],
    *,
    new_iteration: int,
    max_iterations: int,
) -> tuple[list[dict[str, Any]], list[ToolMessage]]:
    remaining = [dict(call) for call in pending_writes]
    if remaining and new_iteration >= max_iterations:
        return [], _build_skipped_write_messages(remaining, _MAX_ITERATIONS_WRITE_SKIP_TEXT)
    return remaining, []


def build_rejected_write_update(
    *,
    turn_messages: Sequence[AnyMessage],
    tool_name: str,
    tool_call_id: str,
    remaining_calls: Sequence[dict[str, Any]],
    comment: str,
    new_iteration: int,
) -> dict[str, Any]:
    clean_comment = comment.strip()
    reason_suffix = f" (사유: {clean_comment})" if clean_comment else ""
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


def normalize_read_tool_result(
    result: Any,
    *,
    tool_name: str,
    tool_call_id: str,
) -> tuple[ToolMessage, list[dict[str, Any]]]:
    extracted_sources: list[dict[str, Any]] = []
    if isinstance(result, ToolMessage):
        artifact = getattr(result, "artifact", None)
        if isinstance(artifact, dict) and isinstance(artifact.get("items"), list):
            extracted_sources.extend(artifact["items"])
        content_str = normalize_tool_output_to_text(result.content)
        status_val = getattr(result, "status", "success")
        msg = ToolMessage(
            content=content_str,
            tool_call_id=tool_call_id,
            name=tool_name,
            status=status_val,
        )
    else:
        msg = ToolMessage(
            content=normalize_tool_output_to_text(result),
            tool_call_id=tool_call_id,
            name=tool_name,
        )
    return msg, extracted_sources


def normalize_write_tool_result(
    result: Any,
    *,
    tool_name: str,
    tool_call_id: str,
) -> ToolMessage:
    content_str = (
        normalize_tool_output_to_text(result.content)
        if isinstance(result, ToolMessage)
        else normalize_tool_output_to_text(result)
    )
    status_val = getattr(result, "status", "success") if isinstance(result, ToolMessage) else "success"
    if status_val == "error" and "FAILED_NO_RETRY" not in content_str:
        content_str = f"FAILED_NO_RETRY: {content_str}"

    return ToolMessage(
        content=content_str,
        tool_call_id=tool_call_id,
        name=tool_name,
        status=status_val,
    )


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


async def _invoke_read_tool(
    *,
    tool: BaseTool | None,
    tool_name: str,
    tool_call_id: str,
    invoke_args: dict[str, Any],
) -> tuple[ToolMessage, list[dict[str, Any]]]:
    if tool is None:
        detail = f"Tool '{tool_name}' is not available."
        return (
            ToolMessage(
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
            [],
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
    except Exception as exc:  # noqa: BLE001 - 도구 예외를 ToolMessage 오류로 격리
        logger.warning(
            "읽기 도구 '%s' 실행 중 예기치 않은 오류 발생: %s",
            tool_name,
            exc,
            extra={"event": "read_tool_error", "tool_name": tool_name},
        )
        return (
            ToolMessage(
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
            [],
        )

    return normalize_read_tool_result(
        result,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
    )


async def _execute_approved_write_tool(
    *,
    tool: BaseTool | None,
    tool_name: str,
    tool_call_id: str,
    approval_id: str,
    display_args: dict[str, Any],
    user_id: str,
    user_key: str,
    emp_code: str | None,
    employment_status: EmploymentStatus | None,
) -> ToolMessage:
    if tool is None:
        detail = f"Write tool '{tool_name}' is not available."
        return _build_write_failure_message(
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            detail=detail,
        )

    with bind_tool_context(
        user_id=user_id,
        user_key=user_key,
        emp_code=emp_code,
        employment_status=employment_status,
        idempotency_key=approval_id,
    ):
        try:
            result = await tool.ainvoke(
                {
                    "name": tool_name,
                    "args": display_args,
                    "id": tool_call_id,
                    "type": "tool_call",
                }
            )
        except Exception as exc:  # noqa: BLE001 - 도구 예외를 ToolMessage 오류로 격리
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

    return normalize_write_tool_result(
        result,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
    )


class ToolExecutionNodes:
    def __init__(self, *, tool_provider: Callable[[], Awaitable[list[BaseTool]]]) -> None:
        self._tool_provider = tool_provider

    async def _execute_single_read_call(
        self,
        call: dict[str, Any],
        *,
        tools_by_name: dict[str, BaseTool],
    ) -> tuple[ToolMessage, list[dict[str, Any]]]:
        tool_name = str(call.get("name", ""))
        tool_call_id = str(call.get("id", ""))
        invoke_args = {} if tool_name == EMPLOYEE_PROFILE_TOOL_NAME else dict(call.get("args") or {})
        tool = tools_by_name.get(tool_name)
        return await _invoke_read_tool(
            tool=tool,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            invoke_args=invoke_args,
        )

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
                user_key=ctx.user_key,
                emp_code=ctx.emp_code,
                employment_status=ctx.employment_status,
                search_mode=ctx.search_mode,
                idempotency_key="",
            ):
                results = await asyncio.gather(
                    *(
                        self._execute_single_read_call(
                            call,
                            tools_by_name=tools_by_name,
                        )
                        for call in read_calls
                    )
                )
            for tool_msg, observed_sources in results:
                new_tool_messages.append(tool_msg)
                new_sources.extend(observed_sources)

        merged_sources = dedupe_sources(list(state.get("sources") or []), new_sources)
        new_iteration = int(state.get("iteration_count") or 0) + 1
        pending_writes, skipped_write_msgs = apply_max_iterations_write_limit(
            write_calls,
            new_iteration=new_iteration,
            max_iterations=ctx.max_iterations,
        )
        new_tool_messages.extend(skipped_write_msgs)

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
        tool_msg = await _execute_approved_write_tool(
            tool=tools_by_name.get(tool_name),
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            approval_id=approval_id,
            display_args=display_args,
            user_id=ctx.user_id,
            user_key=ctx.user_key,
            emp_code=ctx.emp_code,
            employment_status=ctx.employment_status,
        )

        next_remaining, skipped_write_msgs = apply_max_iterations_write_limit(
            remaining_calls,
            new_iteration=new_iteration,
            max_iterations=ctx.max_iterations,
        )
        appended_messages: list[AnyMessage] = [tool_msg, *skipped_write_msgs]

        return {
            "turn_messages": [*turn_messages, *appended_messages],
            "pending_write_calls": next_remaining,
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

        approved, comment_raw = parse_resume_decision(resume_payload)
        new_iteration = int(state.get("iteration_count") or 0) + 1

        if not approved:
            return build_rejected_write_update(
                turn_messages=turn_messages,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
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
