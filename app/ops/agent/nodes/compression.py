from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Literal, cast

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    trim_messages,
)
from langgraph.runtime import Runtime

from app.ops.agent.nodes.streaming import extract_streamable_text
from app.ops.agent.prompts import (
    build_summary_messages,
    truncate_summary_to_token_cap,
)
from app.ops.agent.state import AgentContext, AgentState, get_context
from app.ops.llm import ModelRouter

logger = logging.getLogger(__name__)

PRUNE_TRIGGER_MESSAGES = 6
PRUNE_KEEP_MESSAGES = 4
MIN_PRUNE_MESSAGES = 2


def select_messages_to_prune(
    messages: Sequence[AnyMessage],
    *,
    trigger_messages: int = PRUNE_TRIGGER_MESSAGES,
    keep_messages: int = PRUNE_KEEP_MESSAGES,
) -> tuple[list[AnyMessage], list[AnyMessage]]:
    """`trim_messages`로 엄격한 `HumanMessage` 턴 경계에서 아카이브할 오래된 메시지를 선별한다.

    히스테리시스(`trigger_messages=6`, `keep_messages=4`)를 적용해 매 턴이 아니라 2턴마다 압축을
    실행한다. `len(messages) <= 6` 상한을 유지하면서 요약 LLM 호출과 `ops.checkpoint_blobs` 증가를 줄인다.
    """
    msg_list = list(messages)
    if len(msg_list) <= trigger_messages:
        return [], msg_list

    kept = trim_messages(
        msg_list,
        max_tokens=keep_messages,
        token_counter=len,
        strategy="last",
        start_on="human",
        include_system=False,
        allow_partial=False,
    )
    if not kept or not isinstance(kept[0], HumanMessage):
        return [], msg_list

    cut_index = len(msg_list) - len(kept)
    if cut_index <= 0:
        return [], msg_list

    suffix_aligned = all(
        type(orig) is type(item)
        and getattr(orig, "id", None) == getattr(item, "id", None)
        and getattr(orig, "content", None) == getattr(item, "content", None)
        for orig, item in zip(msg_list[cut_index:], kept, strict=True)
    )
    if suffix_aligned:
        to_remove = [m for m in msg_list[:cut_index] if getattr(m, "id", None)]
        return to_remove, list(msg_list[cut_index:])

    kept_ids = {str(m.id) for m in kept if getattr(m, "id", None)}
    kept_obj_ids = {id(m) for m in kept}
    to_remove = [
        m for m in msg_list if getattr(m, "id", None) and str(m.id) not in kept_ids and id(m) not in kept_obj_ids
    ]
    return to_remove, cast(list[AnyMessage], list(kept))


class CompressionNodes:
    """대화 압축 조건부 라우터와 요약·가지치기 LangGraph 노드 집합."""

    def __init__(self, *, model_router: ModelRouter) -> None:
        self._model_router = model_router

    def route_after_finalize(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["summarize_and_prune", "end"]:
        ctx = get_context(runtime)
        if not ctx.compression_enabled:
            return "end"
        to_remove, _kept = select_messages_to_prune(
            list(state.get("messages") or []),
            trigger_messages=ctx.prune_trigger_messages,
            keep_messages=ctx.prune_keep_messages,
        )
        if len(to_remove) < MIN_PRUNE_MESSAGES:
            return "end"
        return "summarize_and_prune"

    def route_after_simple(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> Literal["summarize_and_prune", "end"]:
        ctx = get_context(runtime)
        if not ctx.compression_enabled:
            return "end"
        messages = list(state.get("messages") or [])
        if len(messages) <= ctx.simple_prune_threshold:
            return "end"
        to_remove, _kept = select_messages_to_prune(
            messages,
            trigger_messages=ctx.prune_trigger_messages,
            keep_messages=ctx.prune_keep_messages,
        )
        if len(to_remove) < MIN_PRUNE_MESSAGES:
            return "end"
        return "summarize_and_prune"

    async def summarize_and_prune(
        self,
        state: AgentState,
        runtime: Runtime[AgentContext],
    ) -> dict[str, Any]:
        ctx = get_context(runtime)
        needs_turn_reset = bool(state.get("turn_messages"))
        noop_update: dict[str, Any] = {"turn_messages": []} if needs_turn_reset else {}
        if not ctx.compression_enabled:
            return noop_update

        messages = list(state.get("messages") or [])
        to_remove, _kept = select_messages_to_prune(
            messages,
            trigger_messages=ctx.prune_trigger_messages,
            keep_messages=ctx.prune_keep_messages,
        )
        if len(to_remove) < MIN_PRUNE_MESSAGES:
            return noop_update

        existing_summary = str(state.get("running_summary") or "")
        summary_prompt = build_summary_messages(
            existing_summary=existing_summary,
            messages_to_archive=to_remove,
            max_tokens=ctx.max_summary_tokens,
        )

        fast_model = self._model_router.get_fast_model()
        try:
            summary_response = await fast_model.ainvoke(summary_prompt)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "대화 압축 요약 실패 (fail-open, 기존 메시지 유지): %s",
                exc,
                extra={"event": "summarize_and_prune_failed", "thread_id": ctx.thread_id},
            )
            return noop_update

        if isinstance(summary_response, AIMessage):
            raw_summary = extract_streamable_text(summary_response)
        else:
            raw_summary = str(summary_response)
        new_summary = truncate_summary_to_token_cap(raw_summary, max_tokens=ctx.max_summary_tokens)
        if not new_summary:
            return noop_update

        update: dict[str, Any] = {
            "running_summary": new_summary,
            "messages": [RemoveMessage(id=str(m.id)) for m in to_remove],
        }
        if needs_turn_reset:
            update["turn_messages"] = []
        return update
