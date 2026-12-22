from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage

from app.ops.api.chat.agent.state import AgentNode

STREAMABLE_NODES: frozenset[str] = frozenset(
    {
        AgentNode.AGENT_REASONER.value,
        AgentNode.FINALIZE_TURN.value,
    }
)

_EXCLUDED_BLOCK_TYPES: frozenset[str] = frozenset(
    {
        "thinking",
        "reasoning",
        "reasoning_content",
        "redacted_thinking",
        "thought",
        "tool_use",
        "tool_call",
        "function_call",
    }
)

_EXCLUDED_BLOCK_KEYS: tuple[str, ...] = (
    "thinking",
    "reasoning",
    "reasoning_content",
    "redacted_thinking",
)


def _extract_block_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    if block.get("thought") is True or any(block.get(key) not in (None, "", False) for key in _EXCLUDED_BLOCK_KEYS):
        return ""
    block_type = str(block.get("type", "")).lower()
    if block_type in _EXCLUDED_BLOCK_TYPES:
        return ""
    if block_type in ("", "text"):
        text = block.get("text")
        if isinstance(text, str) and text:
            return text
    return ""


def extract_streamable_text(message_chunk: Any) -> str:
    if not isinstance(message_chunk, AIMessage):
        return ""
    if getattr(message_chunk, "tool_calls", None) or getattr(message_chunk, "tool_call_chunks", None):
        return ""

    content = getattr(message_chunk, "content", None)
    if not content:
        return ""

    additional_kwargs = getattr(message_chunk, "additional_kwargs", None)
    if isinstance(additional_kwargs, dict):
        if additional_kwargs.get("thought") is True:
            return ""
        extra_type = str(additional_kwargs.get("type", "")).lower()
        if extra_type in _EXCLUDED_BLOCK_TYPES:
            return ""

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        return "".join(_extract_block_text(block) for block in content)

    return ""


def should_stream_chunk(node_name: str | None, message_chunk: Any) -> str:
    if node_name not in STREAMABLE_NODES:
        return ""
    return extract_streamable_text(message_chunk)


def to_clean_ai_message(response: Any) -> AIMessage:
    if not isinstance(response, AIMessage):
        return AIMessage(content=str(response))
    return AIMessage(
        id=response.id,
        content=extract_streamable_text(response),
        response_metadata=dict(response.response_metadata or {}),
        usage_metadata=response.usage_metadata,
    )
