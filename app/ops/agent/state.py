from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AIMessage, AnyMessage
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime

from app.shared.enums import SearchMode

RouteType = Literal["simple", "ops_query"]
StopReason = Literal["completed", "max_iterations_exceeded", "hitl_rejected"]


class AgentNode(StrEnum):
    """Ops 에이전트 StateGraph 노드 식별자."""

    PREPARE_TURN = "prepare_turn"
    INTENT_ROUTER = "intent_router"
    SIMPLE_ANSWER = "simple_answer"
    AGENT_REASONER = "agent_reasoner"
    EXECUTE_READ_TOOLS = "execute_read_tools"
    EXECUTE_WRITE_TOOL = "execute_write_tool"
    FINALIZE_TURN = "finalize_turn"
    SUMMARIZE_AND_PRUNE = "summarize_and_prune"


class AgentState(TypedDict, total=False):
    """HITL 승인 대기와 메모리·압축 상태를 포함한 LangGraph 대화 상태."""

    messages: Annotated[list[AnyMessage], add_messages]
    running_summary: str
    turn_id: str
    turn_messages: list[AnyMessage]
    sources: list[dict[str, Any]]
    profile_memories: list[str]
    pending_write_calls: list[dict[str, Any]]
    iteration_count: int
    route: RouteType
    stop_reason: StopReason | None


@dataclass
class AgentContext:
    """LangGraph `context_schema`로 전달하는 요청별 실행 컨텍스트."""

    user_id: str
    thread_id: str
    turn_id: str = ""
    trace_id: str = ""
    search_mode: SearchMode = SearchMode.HYBRID_RERANK
    routing_enabled: bool = True
    compression_enabled: bool = True
    max_iterations: int = 3
    prune_trigger_messages: int = 6
    prune_keep_messages: int = 4
    simple_prune_threshold: int = 12
    max_summary_tokens: int = 500


def get_context(runtime: Runtime[AgentContext]) -> AgentContext:
    """LangGraph 런타임에서 `AgentContext`를 반환하고 미지정 시 안전한 기본값을 제공한다."""
    if runtime.context is not None:
        return runtime.context
    return AgentContext(user_id="", thread_id="default")


def get_last_ai_turn_message(turn_messages: Sequence[AnyMessage]) -> AIMessage | None:
    """현재 턴 메시지 시퀀스에서 가장 마지막 `AIMessage`를 반환한다."""
    for msg in reversed(turn_messages):
        if isinstance(msg, AIMessage):
            return msg
    return None


def dedupe_sources(
    existing: list[dict[str, Any]],
    new_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """`source_id` 기준으로 중복을 제거하며 가장 높은 점수의 출처 항목을 유지한다."""
    by_id: dict[str, dict[str, Any]] = {}
    for item in [*existing, *new_items]:
        source_id = str(item.get("source_id", ""))
        if not source_id:
            continue
        prev = by_id.get(source_id)
        if prev is None or float(item.get("score", 0.0)) > float(prev.get("score", 0.0)):
            by_id[source_id] = item
    return list(by_id.values())
