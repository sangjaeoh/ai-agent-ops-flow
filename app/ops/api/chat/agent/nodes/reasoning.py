from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime

from app.ops.api.chat.agent.nodes.streaming import to_clean_ai_message
from app.ops.api.chat.agent.prompts import (
    HITL_REJECTED_FALLBACK_SYSTEM_PROMPT,
    MAX_ITERATIONS_FALLBACK_SYSTEM_PROMPT,
    RAG_UNAVAILABLE_FALLBACK_SYSTEM_PROMPT,
    build_ops_system_prompt,
)
from app.ops.api.chat.agent.state import (
    AgentContext,
    AgentState,
    StopReason,
    get_context,
    get_last_ai_turn_message,
)
from app.ops.api.chat.agent.tools import (
    SEARCH_TOOL_NAME,
    has_rag_unavailable_signal,
    split_tool_calls,
)
from app.ops.api.infra.llm import ModelRouter


def trim_conversation_window(
    messages: Sequence[AnyMessage],
    max_turns: int,
) -> list[AnyMessage]:
    msg_list = list(messages)
    if not msg_list:
        return []

    effective_turns = max(1, int(max_turns))
    human_indices = [i for i, m in enumerate(msg_list) if isinstance(m, HumanMessage)]
    if not human_indices or len(human_indices) <= effective_turns:
        return msg_list

    cut_idx = human_indices[-effective_turns]
    leading_system = [m for m in msg_list[: human_indices[0]] if isinstance(m, SystemMessage)]
    return [*leading_system, *msg_list[cut_idx:]]


def decide_next_node_after_reasoner(
    *,
    turn_messages: Sequence[AnyMessage],
    iteration_count: int,
    max_iterations: int,
    stop_reason: StopReason | None,
) -> Literal["execute_read_tools", "execute_write_tool", "finalize_turn"]:
    last_ai = get_last_ai_turn_message(turn_messages)
    tool_calls = list(getattr(last_ai, "tool_calls", None) or []) if last_ai is not None else []

    if not tool_calls:
        return "finalize_turn"

    if iteration_count >= max_iterations:
        return "finalize_turn"

    if stop_reason == "hitl_rejected":
        return "finalize_turn"

    # 같은 턴에서 RAG_SERVICE_UNAVAILABLE을 이미 받았다면 모델이 재호출을 요청해도 검색 루프를 다시 돌지 않는다.
    if has_rag_unavailable_signal(turn_messages) and any(
        str(tc.get("name", "")) == SEARCH_TOOL_NAME for tc in tool_calls
    ):
        return "finalize_turn"

    read_calls, write_calls = split_tool_calls(tool_calls)
    if read_calls:
        return "execute_read_tools"
    if write_calls:
        return "execute_write_tool"
    return "finalize_turn"


def _select_fallback_policy(
    *,
    rag_unavailable: bool,
    iteration_count: int,
    max_iterations: int,
    existing_stop_reason: StopReason | None,
) -> tuple[str, StopReason]:
    if rag_unavailable and iteration_count < max_iterations:
        return RAG_UNAVAILABLE_FALLBACK_SYSTEM_PROMPT, existing_stop_reason or "completed"
    if existing_stop_reason == "hitl_rejected":
        return HITL_REJECTED_FALLBACK_SYSTEM_PROMPT, "hitl_rejected"
    return MAX_ITERATIONS_FALLBACK_SYSTEM_PROMPT, "max_iterations_exceeded"


class ReasoningNodes:
    def __init__(
        self,
        *,
        model_router: ModelRouter,
        tool_provider: Callable[[], Awaitable[list[BaseTool]]],
    ) -> None:
        self._model_router = model_router
        self._tool_provider = tool_provider

    async def prepare_turn(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        del state
        ctx = get_context(runtime)
        return {
            "turn_id": ctx.turn_id,
            "turn_messages": [],
            "sources": [],
            "pending_write_calls": [],
            "iteration_count": 0,
            "stop_reason": None,
        }

    async def agent_reasoner(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        ctx = get_context(runtime)
        chat_model = self._model_router.get_chat_model()
        turn_messages = list(state.get("turn_messages") or [])
        rag_unavailable = has_rag_unavailable_signal(turn_messages)
        already_rejected = state.get("stop_reason") == "hitl_rejected"

        if already_rejected:
            callable_model = chat_model
        else:
            tools = await self._tool_provider()
            if rag_unavailable:
                tools = [t for t in tools if t.name != SEARCH_TOOL_NAME]
            callable_model = chat_model.bind_tools(tools) if tools else chat_model

        trimmed_history = trim_conversation_window(
            state.get("messages") or [],
            ctx.history_window_turns,
        )
        system_prompt = build_ops_system_prompt()
        prompt_messages: list[AnyMessage] = [
            SystemMessage(content=system_prompt),
            *trimmed_history,
            *turn_messages,
        ]
        response = await callable_model.ainvoke(prompt_messages)
        return {
            "turn_messages": [*turn_messages, response],
        }

    def route_after_reasoner(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["execute_read_tools", "execute_write_tool", "finalize_turn"]:
        ctx = get_context(runtime)
        return decide_next_node_after_reasoner(
            turn_messages=list(state.get("turn_messages") or []),
            iteration_count=int(state.get("iteration_count") or 0),
            max_iterations=ctx.max_iterations,
            stop_reason=state.get("stop_reason"),
        )

    async def finalize_turn(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        ctx = get_context(runtime)
        turn_messages = list(state.get("turn_messages") or [])
        last_ai = get_last_ai_turn_message(turn_messages)
        has_unexecuted_tool_calls = bool(getattr(last_ai, "tool_calls", None)) if last_ai is not None else False
        existing_stop_reason = state.get("stop_reason")

        if not has_unexecuted_tool_calls and last_ai is not None:
            # LangGraph stream_mode="messages" 중복 송출을 막기 위해 last_ai.id를 유지한다.
            final_ai = to_clean_ai_message(last_ai)
            stop_reason: StopReason = existing_stop_reason or "completed"
        else:
            # LLM 400 오류를 피하기 위해 미실행 tool_calls가 있는 마지막 AIMessage를 제거하고 도구 없이 폴백 호출한다.
            safe_turn_messages = list(turn_messages)
            if safe_turn_messages and safe_turn_messages[-1] is last_ai:
                safe_turn_messages.pop()

            fallback_prompt, stop_reason = _select_fallback_policy(
                rag_unavailable=has_rag_unavailable_signal(turn_messages),
                iteration_count=int(state.get("iteration_count") or 0),
                max_iterations=ctx.max_iterations,
                existing_stop_reason=existing_stop_reason,
            )
            trimmed_history = trim_conversation_window(
                state.get("messages") or [],
                ctx.history_window_turns,
            )
            system_prompt = build_ops_system_prompt() + "\n\n" + fallback_prompt
            fallback_response = await self._model_router.get_chat_model().ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    *trimmed_history,
                    *safe_turn_messages,
                ]
            )
            final_ai = to_clean_ai_message(fallback_response)

        return {
            "messages": [final_ai],
            "turn_messages": [],
            "pending_write_calls": [],
            "stop_reason": stop_reason,
        }


__all__ = ["ReasoningNodes", "decide_next_node_after_reasoner", "trim_conversation_window"]
