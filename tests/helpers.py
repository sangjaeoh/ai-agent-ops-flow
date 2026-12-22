from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, Field

from app.ops.agent.prompts import RouteDecision
from app.shared.enums import SearchMode
from app.shared.retrieval_contracts import SearchResponse


def parse_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """SSE 응답 본문을 `(event_name, json_payload)` 리스트로 파싱한다."""
    events: list[tuple[str, dict[str, Any]]] = []
    for raw_block in body.strip().split("\n\n"):
        if not raw_block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in raw_block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


class MockAsyncRedisForLua:
    """Acquire/Renew/Release Lua CAS 스크립트를 인메모리로 모방하는 비동기 Redis 테스트 더블."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.store: dict[str, tuple[str, int]] = {}
        self.fail_with = fail_with
        self.eval_calls: list[tuple[str, int, tuple[Any, ...]]] = []

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        self.eval_calls.append((script, numkeys, keys_and_args))
        if self.fail_with is not None:
            raise self.fail_with
        key = str(keys_and_args[0])
        token = str(keys_and_args[1])
        if '"SET"' in script:
            ttl_ms = int(keys_and_args[2])
            if key in self.store:
                return 0
            self.store[key] = (token, ttl_ms)
            return 1
        if '"PEXPIRE"' in script:
            ttl_ms = int(keys_and_args[2])
            existing = self.store.get(key)
            if existing is not None and existing[0] == token:
                self.store[key] = (token, ttl_ms)
                return 1
            return 0
        if '"DEL"' in script:
            existing = self.store.get(key)
            if existing is not None and existing[0] == token:
                del self.store[key]
                return 1
            return 0
        raise AssertionError(f"Unexpected Lua script: {script}")

    async def exists(self, key: str) -> int:
        if self.fail_with is not None:
            raise self.fail_with
        return 1 if key in self.store else 0

    async def aclose(self) -> None:
        return None


class ScriptedChatModel(BaseChatModel):
    """호출마다 바인딩된 도구 목록과 미리 지정한 응답 시퀀스를 재생하는 결정적 테스트 모델."""

    route_result: str = "ops_query"
    scripted_responses: list[Any] = Field(default_factory=list)
    call_log: list[dict[str, Any]] = Field(default_factory=list)
    bound_tool_names: list[str] | None = None
    response_cursor: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-chat-model"

    def _next_step(self) -> Any:
        idx = self.response_cursor
        self.response_cursor += 1
        if idx < len(self.scripted_responses):
            return self.scripted_responses[idx]
        return AIMessage(content="기본 폴백 완료 응답입니다.")

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        step = self._next_step()
        self.call_log.append({"bound_tools": self.bound_tool_names, "message_count": len(messages)})
        if isinstance(step, AIMessage):
            return ChatResult(generations=[ChatGeneration(message=step)])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, kwargs
        step = self._next_step()
        self.call_log.append({"bound_tools": self.bound_tool_names, "message_count": len(messages)})
        if isinstance(step, AIMessage):
            if run_manager is not None and not step.tool_calls:
                chunk = AIMessageChunk(content=step.content, id=step.id)
                await run_manager.on_llm_new_token(
                    step.content if isinstance(step.content, str) else "",
                    chunk=ChatGenerationChunk(message=chunk),
                )
            return ChatResult(generations=[ChatGeneration(message=step)])

        merged: AIMessageChunk | None = None
        for chunk in step:
            gen_chunk = ChatGenerationChunk(message=chunk)
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    chunk.content if isinstance(chunk.content, str) else "",
                    chunk=gen_chunk,
                )
            merged = chunk if merged is None else (merged + chunk)
        assert merged is not None
        final_ai = AIMessage(
            content=merged.content,
            tool_calls=list(merged.tool_calls or []),
            additional_kwargs=dict(merged.additional_kwargs or {}),
        )
        return ChatResult(generations=[ChatGeneration(message=final_ai)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        del stop, kwargs
        step = self._next_step()
        self.call_log.append({"bound_tools": self.bound_tool_names, "message_count": len(messages)})
        if isinstance(step, AIMessage):
            if step.tool_calls:
                tc_chunks = [
                    {
                        "name": tc["name"],
                        "args": json.dumps(tc.get("args", {}), ensure_ascii=False),
                        "id": tc["id"],
                        "index": i,
                    }
                    for i, tc in enumerate(step.tool_calls)
                ]
                msg_chunk = AIMessageChunk(content=step.content, tool_call_chunks=tc_chunks)
            else:
                msg_chunk = AIMessageChunk(content=step.content)
            gen_chunk = ChatGenerationChunk(message=msg_chunk)
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    msg_chunk.content if isinstance(msg_chunk.content, str) else "",
                    chunk=gen_chunk,
                )
            yield gen_chunk
            return

        for chunk in step:
            gen_chunk = ChatGenerationChunk(message=chunk)
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    chunk.content if isinstance(chunk.content, str) else "",
                    chunk=gen_chunk,
                )
            yield gen_chunk

    def bind_tools(self, tools: Sequence[Any], **_kwargs: Any) -> Any:
        tool_names = [getattr(t, "name", str(t)) for t in tools]
        return _BoundScriptedModel(parent=self, bound_tool_names=tool_names)

    def with_structured_output(self, schema: type[BaseModel], **_kwargs: Any) -> Any:
        route_val = self.route_result

        async def _classify(_messages: Any) -> BaseModel:
            self.call_log.append({"structured_output": True, "route": route_val})
            if schema is RouteDecision:
                return RouteDecision(route=route_val)  # type: ignore[arg-type]
            return schema.model_validate({"route": route_val})

        return RunnableLambda(lambda _x: RouteDecision(route=route_val), afunc=_classify)


class _BoundScriptedModel(BaseChatModel):
    parent: Any
    bound_tool_names: list[str]

    @property
    def _llm_type(self) -> str:
        return "bound-scripted-chat-model"

    def _generate(self, messages: list[BaseMessage], **kwargs: Any) -> ChatResult:
        prev = self.parent.bound_tool_names
        self.parent.bound_tool_names = self.bound_tool_names
        try:
            return self.parent._generate(messages, **kwargs)
        finally:
            self.parent.bound_tool_names = prev

    async def _agenerate(self, messages: list[BaseMessage], **kwargs: Any) -> ChatResult:
        prev = self.parent.bound_tool_names
        self.parent.bound_tool_names = self.bound_tool_names
        try:
            return await self.parent._agenerate(messages, **kwargs)
        finally:
            self.parent.bound_tool_names = prev

    async def _astream(self, messages: list[BaseMessage], **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        prev = self.parent.bound_tool_names
        self.parent.bound_tool_names = self.bound_tool_names
        try:
            async for chunk in self.parent._astream(messages, **kwargs):
                yield chunk
        finally:
            self.parent.bound_tool_names = prev


class FakeRetrievalClient:
    """하이브리드 RAG 검색 응답·장애를 결정적으로 시뮬레이션하는 테스트 더블."""

    def __init__(
        self,
        *,
        response: SearchResponse | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self.response = response
        self.fail_with = fail_with
        self.calls: list[dict[str, Any]] = []

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        mode: SearchMode | str = SearchMode.HYBRID_RERANK,
    ) -> SearchResponse:
        self.calls.append({"query": query, "top_k": top_k, "mode": mode})
        if self.fail_with is not None:
            raise self.fail_with
        assert self.response is not None
        return self.response
