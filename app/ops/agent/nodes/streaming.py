from __future__ import annotations

from typing import Any, Literal

from langchain_core.messages import AIMessage

from app.ops.agent.state import AgentNode

STREAMABLE_NODES: frozenset[str] = frozenset(
    {
        AgentNode.SIMPLE_ANSWER.value,
        AgentNode.AGENT_REASONER.value,
        AgentNode.FINALIZE_TURN.value,
    }
)

NODE_TIER_MAP: dict[str, Literal["fast", "main"] | None] = {
    AgentNode.PREPARE_TURN.value: None,
    AgentNode.INTENT_ROUTER.value: "fast",
    AgentNode.SIMPLE_ANSWER.value: "fast",
    AgentNode.AGENT_REASONER.value: "main",
    AgentNode.EXECUTE_READ_TOOLS.value: None,
    AgentNode.EXECUTE_WRITE_TOOL.value: None,
    AgentNode.FINALIZE_TURN.value: "main",
    AgentNode.SUMMARIZE_AND_PRUNE.value: "fast",
}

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
    """thinking·reasoning·redacted 블록과 도구 호출을 제외하고 사용자 노출 텍스트 토큰만 추출한다."""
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
    """허용된 스트리밍 노드에서 나온 청크일 때만 SSE `token`으로 내보낼 텍스트를 반환한다."""
    if node_name not in STREAMABLE_NODES:
        return ""
    return extract_streamable_text(message_chunk)


def to_clean_ai_message(response: Any) -> AIMessage:
    """응답 객체에서 추론 블록을 제거하고 메타데이터·메시지 ID를 유지한 AIMessage를 반환한다."""
    if not isinstance(response, AIMessage):
        return AIMessage(content=str(response))
    return AIMessage(
        id=response.id,
        content=extract_streamable_text(response),
        response_metadata=dict(response.response_metadata or {}),
        usage_metadata=response.usage_metadata,
    )
