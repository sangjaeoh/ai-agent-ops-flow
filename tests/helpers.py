from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import Field

from app.shared.contracts.enums import SearchMode
from app.shared.contracts.retrieval import SearchResponse

EMBEDDING_DIMENSION = 1024
_FEATURE_WORD_RE = re.compile(r"[A-Za-z0-9가-힣-]+")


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
    """Acquire/Release Lua CAS 스크립트를 인메모리로 모방하는 비동기 Redis 테스트 더블."""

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


class FakeStreamingChatModel(BaseChatModel):
    """Deterministic async streaming fake chat model supporting tool calls and thinking blocks."""

    chunks: list[Any] = Field(default_factory=list)
    chunk_delay: float = 0.0
    raise_on_call: Exception | None = None
    raise_after_chunks: Exception | None = None
    model_name: str = "gemini/gemini-3.5-flash-lite"
    tool_calls_to_emit: list[dict[str, Any]] = Field(default_factory=list)
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake-streaming-chat-model"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        self.call_count += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call
        ai_msg = AIMessage(
            content="fake response",
            response_metadata={"model_name": self.model_name},
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        if self.tool_calls_to_emit and kwargs.get("_emit_tool_calls"):
            self.call_count += 1
            ai_msg = AIMessage(
                content="",
                tool_calls=list(self.tool_calls_to_emit),
                response_metadata={"model_name": self.model_name},
                usage_metadata={"input_tokens": 12, "output_tokens": 6, "total_tokens": 18},
            )
            return ChatResult(generations=[ChatGeneration(message=ai_msg)])

        text_parts: list[str] = []
        async for chunk in self._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
            content = chunk.message.content
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(str(block.get("text", "")))
        ai_msg = AIMessage(
            content="".join(text_parts),
            response_metadata={"model_name": self.model_name},
            usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
        )
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        del messages, stop, kwargs
        self.call_count += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call

        items: Sequence[Any] = self.chunks or [
            AIMessageChunk(content=[{"type": "thinking", "text": "hidden thought"}]),
            AIMessageChunk(content=[{"type": "text", "text": "안녕하세요! "}]),
            AIMessageChunk(content=[{"type": "text", "text": "무엇을 도와드릴까요?"}]),
        ]
        last_idx = len(items) - 1
        for idx, item in enumerate(items):
            if self.chunk_delay > 0:
                await asyncio.sleep(self.chunk_delay)
            if isinstance(item, AIMessageChunk):
                msg_chunk = item
            else:
                msg_chunk = AIMessageChunk(content=item)
            if idx == last_idx:
                merged_meta = dict(getattr(msg_chunk, "response_metadata", None) or {})
                merged_meta.setdefault("model_name", self.model_name)
                usage = getattr(msg_chunk, "usage_metadata", None) or {
                    "input_tokens": 12,
                    "output_tokens": 8,
                    "total_tokens": 20,
                }
                msg_chunk = AIMessageChunk(
                    content=msg_chunk.content,
                    additional_kwargs=dict(msg_chunk.additional_kwargs),
                    response_metadata=merged_meta,
                    usage_metadata=usage,
                    tool_call_chunks=list(msg_chunk.tool_call_chunks),
                )
            gen_chunk = ChatGenerationChunk(message=msg_chunk)
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    msg_chunk.content if isinstance(msg_chunk.content, str) else "",
                    chunk=gen_chunk,
                )
            yield gen_chunk

        if self.raise_after_chunks is not None:
            raise self.raise_after_chunks

    def bind_tools(self, tools: Sequence[Any], *, tool_choice: Any = None, **kwargs: Any) -> Any:
        del tools, kwargs
        if tool_choice == "required" and self.tool_calls_to_emit:
            emit_calls = list(self.tool_calls_to_emit)
            model_name = self.model_name

            async def _invoke_tool_call(_messages: Any) -> AIMessage:
                self.call_count += 1
                if self.raise_on_call is not None:
                    raise self.raise_on_call
                return AIMessage(
                    content="",
                    tool_calls=emit_calls,
                    response_metadata={"model_name": model_name},
                    usage_metadata={"input_tokens": 12, "output_tokens": 6, "total_tokens": 18},
                )

            return RunnableLambda(
                lambda _x: AIMessage(content="", tool_calls=emit_calls),
                afunc=_invoke_tool_call,
            )
        return self


def _hash_text_to_unit_vector(text: str, dim: int = EMBEDDING_DIMENSION) -> list[float]:
    """Deterministic bag-of-tokens + character-bigram feature hashing into L2-normalized 1024-d vector."""
    vec = [0.0] * dim
    normalized = text.lower()
    features: list[str] = []
    for tok in _FEATURE_WORD_RE.findall(normalized):
        features.append(f"w:{tok}")
        if len(tok) >= 2:
            for i in range(len(tok) - 1):
                features.append(f"bg:{tok[i : i + 2]}")

    if not features:
        vec[0] = 1.0
        return vec

    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "little")
        idx = val % dim
        sign = 1.0 if (val & 1) == 0 else -1.0
        weight = 2.0 if feat.startswith("w:") else 0.7
        vec[idx] += sign * weight

    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        vec[0] = 1.0
        return vec
    return [x / norm for x in vec]


class FakeEmbeddings(Embeddings):
    """Deterministic 1024-dim fake embeddings for fast CI tests without loading ONNX models."""

    def __init__(
        self,
        *,
        dim: int = EMBEDDING_DIMENSION,
        delay_sec: float = 0.0,
        gate_event: asyncio.Event | None = None,
        fail_with: Exception | None = None,
        on_embed_documents: Callable[[list[str]], Awaitable[None] | None] | None = None,
    ) -> None:
        self.dim = dim
        self.delay_sec = delay_sec
        self.gate_event = gate_event
        self.fail_with = fail_with
        self.on_embed_documents = on_embed_documents
        self.embed_documents_calls = 0
        self.embed_query_calls = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_documents_calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return [_hash_text_to_unit_vector(t, self.dim) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.embed_query_calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return _hash_text_to_unit_vector(text, self.dim)

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.on_embed_documents is not None:
            maybe = self.on_embed_documents(texts)
            if asyncio.iscoroutine(maybe):
                await maybe
        return self.embed_documents(texts)

    async def aembed_query(self, text: str) -> list[float]:
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        return self.embed_query(text)


class FakeReranker:
    """Deterministic token-overlap fake reranker outputting calibrated [0.0, 1.0] scores."""

    def __init__(
        self,
        *,
        delay_sec: float = 0.0,
        gate_event: asyncio.Event | None = None,
        fail_with: Exception | None = None,
        score_fn: Callable[[str, str], float] | None = None,
    ) -> None:
        self.delay_sec = delay_sec
        self.gate_event = gate_event
        self.fail_with = fail_with
        self.score_fn = score_fn
        self.calls = 0

    def _default_score(self, query: str, doc: str) -> float:
        # Lazy import avoids polluting sys.modules with kiwipiepy during non-NLP tests.
        from app.knowledge.common.tokenizer import extract_tokens

        q_tokens = {t.lower() for t in extract_tokens(query) if len(t) >= 2}
        if not q_tokens:
            return 0.0
        doc_lower = doc.lower()
        hits = sum(1 for tok in q_tokens if tok in doc_lower)
        ratio = hits / len(q_tokens)
        return round(1.0 / (1.0 + math.exp(-8.0 * (ratio - 0.30))), 4)

    def score(self, query: str, documents: list[str]) -> list[float]:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        fn = self.score_fn or self._default_score
        return [float(fn(query, doc)) for doc in documents]

    async def ascore(self, query: str, documents: list[str]) -> list[float]:
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        return self.score(query, documents)
