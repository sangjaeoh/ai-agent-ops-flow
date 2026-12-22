from __future__ import annotations

import re
import uuid
from contextlib import suppress
from typing import Any

from fastapi import status
from langchain_core.messages import AIMessage, HumanMessage

from app.ops.agent.graph import extract_streamable_text
from app.ops.agent.state import AgentNode
from app.ops.domain.schemas import ApprovalRequiredEventPayload
from app.ops.errors import ApiError
from app.ops.observability import ObservabilityManager
from app.shared.logging import trace_id_var

_W3C_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def has_checkpointer(graph: Any) -> bool:
    return getattr(graph, "checkpointer", None) is not None and callable(getattr(graph, "aget_state", None))


async def get_thread_snapshot(graph: Any, thread_id: str) -> Any | None:
    if not has_checkpointer(graph):
        return None
    return await graph.aget_state({"configurable": {"thread_id": thread_id}})


def snapshot_exists(snapshot: Any | None) -> bool:
    if snapshot is None:
        return False
    return (
        getattr(snapshot, "created_at", None) is not None
        or bool(getattr(snapshot, "metadata", None))
        or bool(getattr(snapshot, "values", None))
    )


def extract_pending_interrupt(snapshot: Any | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    interrupts = getattr(snapshot, "interrupts", None) or ()
    if not interrupts:
        return None
    first = interrupts[0]
    value = getattr(first, "value", first)
    if isinstance(value, dict):
        return dict(value)
    return {"value": value}


def extract_interrupt_payload(raw_interrupts: Any, thread_id: str) -> ApprovalRequiredEventPayload | None:
    if not raw_interrupts:
        return None
    first = raw_interrupts[0] if isinstance(raw_interrupts, (list, tuple)) else raw_interrupts
    value = getattr(first, "value", first)
    if not isinstance(value, dict):
        return None
    return ApprovalRequiredEventPayload(
        thread_id=str(value.get("thread_id") or thread_id),
        approval_id=str(value.get("approval_id") or ""),
        tool_name=str(value.get("tool_name") or ""),
        arguments=dict(value.get("arguments") or {}),
    )


def resolve_chat_trace_id(obs: ObservabilityManager) -> str:
    current_trace = trace_id_var.get()
    if isinstance(current_trace, str) and _W3C_TRACE_ID_RE.fullmatch(current_trace):
        return current_trace
    return obs.create_trace_id()


def normalize_turn_uuid(raw: str | None) -> str:
    if raw:
        with suppress(ValueError):
            return str(uuid.UUID(str(raw).strip()))
    return str(uuid.uuid4())


def extract_last_human_messages(messages: Any) -> list[HumanMessage]:
    if not isinstance(messages, list):
        return []
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            return [msg]
    return []


def extract_final_ai_text(node_name: str, state_delta: dict[str, Any]) -> str | None:
    if node_name not in (AgentNode.SIMPLE_ANSWER, AgentNode.FINALIZE_TURN):
        return None
    raw_messages = state_delta.get("messages")
    if not isinstance(raw_messages, list):
        return None
    for msg in reversed(raw_messages):
        if isinstance(msg, AIMessage):
            return extract_streamable_text(msg)
    return None


def assert_thread_ownership_if_known(
    snapshot: Any | None,
    audit_owner: str | None,
    *,
    thread_id: str,
    user_id: str,
) -> None:
    if audit_owner is not None and str(audit_owner) != user_id:
        raise ApiError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="forbidden",
            detail=f"Thread '{thread_id}' belongs to another user.",
        )
    if snapshot_exists(snapshot):
        snap_owner = (getattr(snapshot, "metadata", None) or {}).get("user_id")
        if snap_owner is not None and str(snap_owner) != user_id:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=f"Thread '{thread_id}' belongs to another user.",
            )
        if snap_owner is None and audit_owner is None:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=f"Thread '{thread_id}' belongs to another user.",
            )
