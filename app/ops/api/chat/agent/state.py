from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AIMessage, AnyMessage
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime

from app.ops.api.domain.identity import EmploymentStatus
from app.shared.contracts.enums import SearchMode

StopReason = Literal["completed", "max_iterations_exceeded", "hitl_rejected"]


class AgentNode(StrEnum):
    PREPARE_TURN = "prepare_turn"
    AGENT_REASONER = "agent_reasoner"
    EXECUTE_READ_TOOLS = "execute_read_tools"
    EXECUTE_WRITE_TOOL = "execute_write_tool"
    FINALIZE_TURN = "finalize_turn"


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    turn_id: str
    turn_messages: list[AnyMessage]
    sources: list[dict[str, Any]]
    pending_write_calls: list[dict[str, Any]]
    iteration_count: int
    stop_reason: StopReason | None


@dataclass
class AgentContext:
    user_id: str
    thread_id: str
    user_key: str = ""
    emp_code: str | None = None
    employment_status: EmploymentStatus | None = None
    turn_id: str = ""
    trace_id: str = ""
    search_mode: SearchMode = SearchMode.HYBRID_RERANK
    max_iterations: int = 3
    history_window_turns: int = 8


def get_context(runtime: Runtime[AgentContext]) -> AgentContext:
    if runtime.context is not None:
        return runtime.context
    return AgentContext(user_id="", thread_id="default")


def get_last_ai_turn_message(turn_messages: Sequence[AnyMessage]) -> AIMessage | None:
    for msg in reversed(turn_messages):
        if isinstance(msg, AIMessage):
            return msg
    return None


def dedupe_sources(
    existing: list[dict[str, Any]],
    new_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for item in [*existing, *new_items]:
        source_id = str(item.get("source_id", ""))
        if not source_id:
            continue
        prev = by_id.get(source_id)
        if prev is None or float(item.get("score", 0.0)) > float(prev.get("score", 0.0)):
            by_id[source_id] = item
    return list(by_id.values())
