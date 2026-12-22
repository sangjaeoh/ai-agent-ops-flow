from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from langchain_core.messages import AnyMessage, SystemMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime

from app.ops.agent.memory import load_profile_memories
from app.ops.agent.nodes.streaming import to_clean_ai_message
from app.ops.agent.prompts import (
    HITL_REJECTED_FALLBACK_SYSTEM_PROMPT,
    MAX_ITERATIONS_FALLBACK_SYSTEM_PROMPT,
    RAG_UNAVAILABLE_FALLBACK_SYSTEM_PROMPT,
    ROUTER_SYSTEM_PROMPT,
    RouteDecision,
    build_ops_system_prompt,
    build_simple_system_prompt,
)
from app.ops.agent.state import (
    AgentContext,
    AgentState,
    StopReason,
    get_context,
    get_last_ai_turn_message,
)
from app.ops.agent.tools import (
    SEARCH_TOOL_NAME,
    has_rag_unavailable_signal,
    split_tool_calls,
)
from app.ops.llm import ModelRouter
from app.ops.observability import observed_span


def _select_fallback_policy(
    *,
    rag_unavailable: bool,
    iteration_count: int,
    max_iterations: int,
    existing_stop_reason: StopReason | None,
) -> tuple[str, StopReason]:
    """강제 폴백 응답에 사용할 시스템 프롬프트와 종료 사유를 결정한다."""
    if rag_unavailable and iteration_count < max_iterations:
        return RAG_UNAVAILABLE_FALLBACK_SYSTEM_PROMPT, existing_stop_reason or "completed"
    if existing_stop_reason == "hitl_rejected":
        return HITL_REJECTED_FALLBACK_SYSTEM_PROMPT, "hitl_rejected"
    return MAX_ITERATIONS_FALLBACK_SYSTEM_PROMPT, "max_iterations_exceeded"


def _record_routing_bypass() -> None:
    with observed_span(name="intent_router", as_type="span") as span:
        span.set_result(
            metadata={
                "route": "ops_query",
                "routing_enabled": False,
                "bypassed": True,
            },
            output={"route": "ops_query", "routing_enabled": False},
        )


class ReasoningNodes:
    """턴 준비, 의도 라우팅, 추론, 턴 마무리 LangGraph 노드 집합."""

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
        profile_memories = await load_profile_memories(runtime.store, ctx.user_id)
        return {
            "turn_id": ctx.turn_id,
            "turn_messages": [],
            "sources": [],
            "profile_memories": profile_memories,
            "pending_write_calls": [],
            "iteration_count": 0,
            "stop_reason": None,
        }

    async def _classify_intent(
        self,
        messages: Sequence[AnyMessage],
        *,
        routing_enabled: bool,
    ) -> Literal["simple", "ops_query"]:
        with observed_span(name="intent_router", as_type="span") as span:
            classifier = self._model_router.get_fast_model().with_structured_output(RouteDecision)
            try:
                decision = await classifier.ainvoke([SystemMessage(content=ROUTER_SYSTEM_PROMPT), *messages])
            except Exception as exc:
                span.set_error(
                    metadata={
                        "routing_enabled": routing_enabled,
                        "error_type": type(exc).__name__,
                        "latency_ms": span.elapsed_ms,
                    },
                    status_message=f"intent_router failed ({type(exc).__name__}): {exc}",
                )
                raise

            route: Literal["simple", "ops_query"]
            if isinstance(decision, RouteDecision):
                route = decision.route
            elif isinstance(decision, dict) and decision.get("route") in ("simple", "ops_query"):
                route = decision["route"]
            else:
                route = "ops_query"

            span.set_result(
                metadata={
                    "route": route,
                    "routing_enabled": routing_enabled,
                    "latency_ms": span.elapsed_ms,
                },
                output={"route": route, "routing_enabled": routing_enabled},
            )
            return route

    def entry_selector(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["intent_router", "agent_reasoner"]:
        del state
        ctx = get_context(runtime)
        if not ctx.routing_enabled:
            _record_routing_bypass()
            return "agent_reasoner"
        return "intent_router"

    async def intent_router(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        ctx = get_context(runtime)
        route = await self._classify_intent(
            list(state.get("messages") or []),
            routing_enabled=ctx.routing_enabled,
        )
        return {"route": route}

    def route_selector(self, state: AgentState) -> Literal["simple_answer", "agent_reasoner"]:
        if state.get("route") == "simple":
            return "simple_answer"
        return "agent_reasoner"

    async def simple_answer(self, state: AgentState) -> dict[str, Any]:
        simple_prompt = build_simple_system_prompt(
            running_summary=state.get("running_summary") or "",
            profile_memories=list(state.get("profile_memories") or []),
        )
        response = await self._model_router.get_fast_model().ainvoke(
            [SystemMessage(content=simple_prompt), *state.get("messages", [])]
        )
        return {
            "messages": [to_clean_ai_message(response)],
            "route": "simple",
            "stop_reason": "completed",
        }

    async def agent_reasoner(self, state: AgentState) -> dict[str, Any]:
        main_model = self._model_router.get_main_model()
        turn_messages = list(state.get("turn_messages") or [])
        rag_unavailable = has_rag_unavailable_signal(turn_messages)
        already_rejected = state.get("stop_reason") == "hitl_rejected"

        if already_rejected:
            callable_model = main_model
        else:
            tools = await self._tool_provider()
            if rag_unavailable:
                tools = [t for t in tools if t.name != SEARCH_TOOL_NAME]
            callable_model = main_model.bind_tools(tools) if tools else main_model

        system_prompt = build_ops_system_prompt(
            running_summary=state.get("running_summary") or "",
            profile_memories=list(state.get("profile_memories") or []),
        )
        prompt_messages: list[AnyMessage] = [
            SystemMessage(content=system_prompt),
            *(state.get("messages") or []),
            *turn_messages,
        ]
        response = await callable_model.ainvoke(prompt_messages)
        return {
            "route": "ops_query",
            "turn_messages": [*turn_messages, response],
        }

    def route_after_reasoner(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["execute_read_tools", "execute_write_tool", "finalize_turn"]:
        ctx = get_context(runtime)
        turn_messages = list(state.get("turn_messages") or [])
        last_ai = get_last_ai_turn_message(turn_messages)
        tool_calls = list(getattr(last_ai, "tool_calls", None) or []) if last_ai is not None else []

        if not tool_calls:
            return "finalize_turn"

        iteration_count = int(state.get("iteration_count") or 0)
        if iteration_count >= ctx.max_iterations:
            return "finalize_turn"

        if state.get("stop_reason") == "hitl_rejected":
            return "finalize_turn"

        # Fail-Closed 가드레일: 같은 턴에서 RAG_SERVICE_UNAVAILABLE을 이미 받았다면
        # 모델이 재호출을 요청해도 search_workspace_knowledge 루프를 다시 돌지 않는다.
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
            # 정상 종료: LangGraph stream_mode="messages" 중복 송출을 막기 위해 last_ai.id를 유지한다.
            final_ai = to_clean_ai_message(last_ai)
            stop_reason: StopReason = existing_stop_reason or "completed"
        else:
            # tools=[] 강제 폴백: LLM 400 오류를 피하기 위해 미실행 AIMessage(tool_calls=...)를 제거한다.
            safe_turn_messages = list(turn_messages)
            if safe_turn_messages and safe_turn_messages[-1] is last_ai:
                safe_turn_messages.pop()

            fallback_prompt, stop_reason = _select_fallback_policy(
                rag_unavailable=has_rag_unavailable_signal(turn_messages),
                iteration_count=int(state.get("iteration_count") or 0),
                max_iterations=ctx.max_iterations,
                existing_stop_reason=existing_stop_reason,
            )
            system_prompt = (
                build_ops_system_prompt(
                    running_summary=state.get("running_summary") or "",
                    profile_memories=list(state.get("profile_memories") or []),
                )
                + "\n\n"
                + fallback_prompt
            )
            fallback_response = await self._model_router.get_main_model().ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    *(state.get("messages") or []),
                    *safe_turn_messages,
                ]
            )
            final_ai = to_clean_ai_message(fallback_response)

        return {
            "messages": [final_ai],
            "turn_messages": [],
            "pending_write_calls": [],
            "route": "ops_query",
            "stop_reason": stop_reason,
        }


__all__ = ["ReasoningNodes"]
