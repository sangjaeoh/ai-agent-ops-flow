from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import threading
import time
from typing import Any

import anyio
import httpx
import pytest
from langchain_core.exceptions import IncompleteStreamError
from langchain_core.messages import (
    AIMessageChunk,
    HumanMessage,
    HumanMessageChunk,
    SystemMessage,
    SystemMessageChunk,
    ToolMessage,
    ToolMessageChunk,
)
from psycopg_pool import PoolTimeout
from redis.exceptions import NoScriptError
from starlette.requests import ClientDisconnect

from app.ops.agent.graph import (
    STREAMABLE_NODES,
    AgentContext,
    build_ops_graph,
    extract_streamable_text,
    make_approval_id,
    should_stream_chunk,
)
from app.ops.chat import service as chat_service_module
from app.ops.chat.service import ChatService
from app.ops.chat.sse import GraphStreamTranslator, create_sse_stream_response
from app.ops.chat.sse_protocol import LockReleasingStreamingResponse
from app.ops.config import OpsSettings
from app.ops.domain.schemas import ChatResumeRequest, ChatStreamRequest
from app.ops.llm import ModelRouter
from app.ops.locks import InMemoryThreadLock, LockLease, RedisThreadLock
from app.ops.main import create_app
from app.ops.runtime import OpsRuntime, run_bounded_obs_shutdown
from app.shared.events import MAX_EVENT_PAYLOAD_BYTES, EventPayloadTooLargeError
from tests.conftest import FakeStreamingChatModel
from tests.helpers import parse_sse_events


class TestStreamableNodesAndFiltering:
    def test_streamable_nodes_blocks_internal_nodes(self) -> None:
        chunk = AIMessageChunk(content="internal routing output")
        assert "intent_router" not in STREAMABLE_NODES
        assert "summarize_and_prune" not in STREAMABLE_NODES
        assert should_stream_chunk("intent_router", chunk) == ""
        assert should_stream_chunk("summarize_and_prune", chunk) == ""
        assert should_stream_chunk("prepare_turn", chunk) == ""
        assert should_stream_chunk(None, chunk) == ""

    @pytest.mark.parametrize("node_name", ["simple_answer", "agent_reasoner", "finalize_turn"])
    def test_streamable_nodes_allows_user_facing_nodes(self, node_name: str) -> None:
        chunk = AIMessageChunk(content="hello")
        assert should_stream_chunk(node_name, chunk) == "hello"

    def test_extract_excludes_thinking_reasoning_content_redacted_thinking_and_tool_blocks(self) -> None:
        chunk = AIMessageChunk(
            content=[
                {"type": "thinking", "thinking": "GEMINI_NATIVE_THINKING", "signature": "sig123"},
                {"type": "thinking", "text": "SECRET_THINKING"},
                {"type": "reasoning", "text": "SECRET_REASONING"},
                {"type": "reasoning_content", "text": "SECRET_REASONING_CONTENT"},
                {"type": "redacted_thinking", "text": "SECRET_REDACTED_THINKING"},
                {"type": "thought", "text": "SECRET_THOUGHT"},
                {"type": "text", "text": "HIDDEN_FLAGGED", "thought": True},
                {"type": "tool_use", "name": "search_workspace_knowledge", "input": {}},
                {"type": "text", "text": "공개 텍스트 ", "extras": {"signature": "sig456"}},
                {"type": "text", "text": "입니다."},
            ]
        )
        extracted = extract_streamable_text(chunk)
        assert extracted == "공개 텍스트 입니다."
        for forbidden in ("GEMINI_NATIVE_THINKING", "sig123", "sig456", "SECRET_", "HIDDEN_FLAGGED"):
            assert forbidden not in extracted

        # Untyped blocks carrying non-empty reasoning_content / redacted_thinking keys must also be filtered
        untyped_chunk = AIMessageChunk(
            content=[
                {"reasoning_content": "hidden rc", "text": "DO_NOT_SHOW_RC"},
                {"redacted_thinking": "hidden rt", "text": "DO_NOT_SHOW_RT"},
                {"text": "safe text"},
            ]
        )
        assert extract_streamable_text(untyped_chunk) == "safe text"

        # Valid text blocks with nullable/falsy reasoning metadata must NOT be dropped
        nullable_meta_chunk = AIMessageChunk(
            content=[
                {"type": "text", "text": "안녕하세요", "thinking": None, "reasoning_content": ""},
            ]
        )
        assert extract_streamable_text(nullable_meta_chunk) == "안녕하세요"

        # additional_kwargs type block
        kw_rc_chunk = AIMessageChunk(content="hidden", additional_kwargs={"type": "reasoning_content"})
        kw_rt_chunk = AIMessageChunk(content="hidden", additional_kwargs={"type": "redacted_thinking"})
        assert extract_streamable_text(kw_rc_chunk) == ""
        assert extract_streamable_text(kw_rt_chunk) == ""

    def test_extract_excludes_tool_call_chunks_and_non_ai_messages(self) -> None:
        tool_chunk = AIMessageChunk(
            content="",
            tool_call_chunks=[{"name": "get_employee_profile", "args": "{}", "id": "call_1", "index": 0}],
        )
        assert extract_streamable_text(tool_chunk) == ""
        assert extract_streamable_text(ToolMessage(content="tool output", tool_call_id="c1")) == ""
        assert extract_streamable_text(ToolMessageChunk(content="tool chunk output", tool_call_id="c1")) == ""
        assert extract_streamable_text(HumanMessage(content="user text")) == ""
        assert extract_streamable_text(HumanMessageChunk(content="user chunk")) == ""
        assert extract_streamable_text(SystemMessage(content="system prompt")) == ""
        assert extract_streamable_text(SystemMessageChunk(content="system chunk")) == ""

        flagged_chunk = AIMessageChunk(content="hidden thought", additional_kwargs={"thought": True})
        assert extract_streamable_text(flagged_chunk) == ""

        # Text alongside tool_calls / tool_call_chunks must NOT leak as streamable text
        text_with_tool_call = AIMessageChunk(
            content="먼저 조회하겠습니다.",
            tool_calls=[{"name": "search_workspace_knowledge", "args": {"query": "경비"}, "id": "tc1"}],
        )
        text_with_tool_chunk = AIMessageChunk(
            content="조회 중...",
            tool_call_chunks=[{"name": "search_workspace_knowledge", "args": "{}", "id": "tc1", "index": 0}],
        )
        assert extract_streamable_text(text_with_tool_call) == ""
        assert extract_streamable_text(text_with_tool_chunk) == ""

    def test_make_approval_id_is_deterministic_and_normalizes_long_thought_signature_ids(self) -> None:
        long_gemini_id = "call_abc123__thought__" + ("x" * 120)
        aid_1 = make_approval_id("thread-42", long_gemini_id)
        aid_2 = make_approval_id("thread-42", long_gemini_id)
        aid_other = make_approval_id("thread-42", "call_xyz789")

        assert aid_1 == aid_2
        assert aid_1 != aid_other
        assert re.fullmatch(r"thread-42:[0-9a-f]{16}", aid_1)


class TestChatSseStreamingAndErrors:
    async def test_simple_route_streams_status_token_done_without_thinking(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            chunks=[
                AIMessageChunk(content=[{"type": "thinking", "text": "DO_NOT_LEAK_FAST"}]),
                AIMessageChunk(content=[{"type": "reasoning_content", "text": "DO_NOT_LEAK_RC"}]),
                AIMessageChunk(content=[{"type": "text", "text": "안녕하세요! "}]),
                AIMessageChunk(content=[{"type": "text", "text": "도움을 드릴 수 있습니다."}]),
            ],
        )
        fake_main = FakeStreamingChatModel(route_result="ops_query")
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fake_fast, main_model=fake_main),
            open_db_pool=False,
            open_redis=False,
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"message": "안녕하세요, 무엇을 도와줄 수 있나요?"},
                    headers={"X-User-Id": "EMP-001"},
                )

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"
        assert "x-trace-id" in resp.headers

        events = parse_sse_events(resp.text)
        assert events[0][0] == "status"
        thread_id = events[0][1]["thread_id"]
        assert isinstance(thread_id, str) and len(thread_id) > 0

        tokens = "".join(data["content"] for name, data in events if name == "token")
        assert tokens == "안녕하세요! 도움을 드릴 수 있습니다."
        assert "DO_NOT_LEAK_FAST" not in resp.text
        assert "DO_NOT_LEAK_RC" not in resp.text
        assert '{"route": "simple"}' not in resp.text

        done_events = [data for name, data in events if name == "done"]
        assert len(done_events) == 1
        done = done_events[0]
        assert done["thread_id"] == thread_id
        assert re.fullmatch(r"[0-9a-f]{32}", done["trace_id"])
        assert done["route"] == "simple"
        assert done["stop_reason"] == "completed"
        assert done["iterations"] == 0
        assert isinstance(done["latency_ms"], int)

    async def test_ops_route_uses_main_tier_and_hides_redacted_thinking(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_fast = FakeStreamingChatModel(route_result="ops_query")
        fake_main = FakeStreamingChatModel(
            route_result="ops_query",
            chunks=[
                AIMessageChunk(content=[{"type": "redacted_thinking", "text": "DO_NOT_LEAK_MAIN"}]),
                AIMessageChunk(content=[{"type": "text", "text": "[Ops 응답] "}]),
                AIMessageChunk(content=[{"type": "text", "text": "경비 규정 질의를 접수했습니다."}]),
            ],
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fake_fast, main_model=fake_main),
            open_db_pool=False,
            open_redis=False,
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "thread-ops-1", "message": "사내 규정 제4조 2항 경비 한도 알려줘."},
                    headers={"X-User-Id": "EMP-001"},
                )

        assert resp.status_code == 200
        events = parse_sse_events(resp.text)
        status_nodes = [(data["node"], data["tier"]) for name, data in events if name == "status"]
        assert ("agent_reasoner", "main") in status_nodes
        tokens = "".join(data["content"] for name, data in events if name == "token")
        assert tokens == "[Ops 응답] 경비 규정 질의를 접수했습니다."
        assert "DO_NOT_LEAK_MAIN" not in resp.text

    async def test_routing_disabled_bypasses_intent_router_to_agent_reasoner(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            raise_on_call=AssertionError("fast model must not be called when routing_enabled=False"),
        )
        fake_main = FakeStreamingChatModel(
            route_result="ops_query",
            chunks=[AIMessageChunk(content=[{"type": "text", "text": "라우팅 우회 응답"}])],
        )
        graph = build_ops_graph(ModelRouter(settings, fast_model=fake_fast, main_model=fake_main))

        executed_nodes: list[str] = []
        streamed_tokens: list[str] = []
        context = AgentContext(
            user_id="EMP-001",
            thread_id="bypass-thread",
            trace_id="0" * 32,
            routing_enabled=False,
            compression_enabled=False,
        )
        async for part in graph.astream(
            {"messages": [HumanMessage(content="안녕하세요")]},
            context=context,
            stream_mode=["messages", "updates"],
            version="v2",
        ):
            if part.get("type") == "messages":
                msg_chunk, metadata = part["data"]
                node_name = metadata.get("langgraph_node") if isinstance(metadata, dict) else None
                text = should_stream_chunk(node_name, msg_chunk)
                if text:
                    streamed_tokens.append(text)
            elif part.get("type") == "updates":
                executed_nodes.extend(part["data"].keys())

        assert executed_nodes == ["prepare_turn", "agent_reasoner", "finalize_turn"]
        assert fake_fast.call_count == 0
        assert fake_main.call_count == 1
        assert "".join(streamed_tokens) == "라우팅 우회 응답"

    @pytest.mark.parametrize("fail_on", ["start", "mid_stream"])
    async def test_asgi_24_disconnect_oserror_releases_thread_lock_once_immediately(self, fail_on: str) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "chunk-a "}]),
                AIMessageChunk(content=[{"type": "text", "text": "chunk-b"}]),
            ],
        )

        class CountingLock(InMemoryThreadLock):
            def __init__(self) -> None:
                super().__init__()
                self.release_calls = 0

            async def release(self, lease: LockLease) -> bool:
                self.release_calls += 1
                return await super().release(lease)

        counting_lock = CountingLock()
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fake_fast, main_model=fake_fast),
            thread_lock=counting_lock,
            open_db_pool=False,
            open_redis=False,
        )

        thread_id = f"asgi24-disconnect-{fail_on}"
        body_bytes = json.dumps({"thread_id": thread_id, "message": "안녕"}).encode("utf-8")
        request_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if fail_on == "start" and message["type"] == "http.response.start":
                raise OSError("Broken pipe on response.start")
            if (
                fail_on == "mid_stream"
                and message["type"] == "http.response.body"
                and b"event: token" in message.get("body", b"")
            ):
                raise OSError("Broken pipe mid-stream")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/chat/stream",
            "raw_path": b"/api/v1/chat/stream",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"x-user-id", b"EMP-001"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
        }

        async with app.router.lifespan_context(app):
            with pytest.raises(ClientDisconnect):
                await app(scope, receive, send)

            assert await counting_lock.is_locked(thread_id) is False
            # Single release owner invariant: released exactly once!
            assert counting_lock.release_calls == 1
            assert app.state.runtime.metrics.active_sse_connections._value.get() == 0.0

    async def test_error_mapping_configuration_incomplete_stream_and_generic_runtime_error(self) -> None:
        empty_key_settings = OpsSettings(
            app_env="local",
            litellm_master_key="",
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        cfg_app = create_app(settings=empty_key_settings, open_db_pool=False, open_redis=False)
        async with cfg_app.router.lifespan_context(cfg_app):
            transport = httpx.ASGITransport(app=cfg_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                cfg_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "cfg-err-thread", "message": "안녕"},
                )
            cfg_errors = [data for name, data in parse_sse_events(cfg_resp.text) if name == "error"]
            assert cfg_errors == [
                {
                    "code": "configuration_error",
                    "message": "LITELLM_MASTER_KEY is not configured.",
                    "retryable": False,
                    "partial": False,
                }
            ]
            assert await cfg_app.state.runtime.thread_lock.is_locked("cfg-err-thread") is False

        # Mid-stream IncompleteStreamError -> stream_interrupted (retryable=True, partial=True)
        eof_model = FakeStreamingChatModel(
            route_result="simple",
            chunks=[AIMessageChunk(content=[{"type": "text", "text": "부분 응답"}])],
            raise_after_chunks=IncompleteStreamError("Stream ended without a finish signal"),
        )
        eof_app = create_app(
            settings=empty_key_settings,
            model_router=ModelRouter(empty_key_settings, fast_model=eof_model, main_model=eof_model),
            open_db_pool=False,
            open_redis=False,
        )
        async with eof_app.router.lifespan_context(eof_app):
            transport = httpx.ASGITransport(app=eof_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                eof_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "eof-thread", "message": "안녕"},
                )
            eof_errors = [data for name, data in parse_sse_events(eof_resp.text) if name == "error"]
            assert len(eof_errors) == 1
            assert eof_errors[0]["code"] == "stream_interrupted"
            assert eof_errors[0]["retryable"] is True
            assert eof_errors[0]["partial"] is True

        # Unexpected RuntimeError -> stream_error without leaking message
        failing_runtime = FakeStreamingChatModel(
            route_result="simple",
            raise_on_call=RuntimeError("INTERNAL_SECRET_STACK_DETAIL"),
        )
        rt_app = create_app(
            settings=empty_key_settings,
            model_router=ModelRouter(empty_key_settings, fast_model=failing_runtime, main_model=failing_runtime),
            open_db_pool=False,
            open_redis=False,
        )
        async with rt_app.router.lifespan_context(rt_app):
            transport = httpx.ASGITransport(app=rt_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                rt_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "rt-err-thread", "message": "안녕"},
                )
            rt_errors = [data for name, data in parse_sse_events(rt_resp.text) if name == "error"]
            assert len(rt_errors) == 1
            assert rt_errors[0]["code"] == "stream_error"
            assert rt_errors[0]["retryable"] is False
            assert rt_errors[0]["partial"] is False
            assert "INTERNAL_SECRET_STACK_DETAIL" not in rt_resp.text

    async def test_validation_system_endpoints_and_prometheus_metrics_normalization(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                blank_resp = await client.post("/api/v1/chat/stream", json={"message": "   "})
                assert blank_resp.status_code == 422
                assert blank_resp.json()["code"] == "validation_error"

                too_long_resp = await client.post("/api/v1/chat/stream", json={"message": "a" * 4001})
                assert too_long_resp.status_code == 422
                assert too_long_resp.json()["code"] == "validation_error"

                index_resp = await client.get("/")
                assert index_resp.status_code == 200
                assert "text/html" in index_resp.headers["content-type"]
                assert "/ready" in index_resp.text

                # /health is pure liveness 200 even when DB pool is closed
                health_resp = await client.get("/health")
                assert health_resp.status_code == 200
                assert health_resp.json() == {"status": "ok", "service": "api"}

                # /ready fails 503 when ops_engine is absent
                ready_resp = await client.get("/ready")
                assert ready_resp.status_code == 503
                assert ready_resp.headers["retry-after"] == "5"
                assert ready_resp.json() == {"status": "not_ready", "ops_db": "error", "draining": False}

                # Unmatched 404 and 405 routes must return {"code", "detail"} and normalize path in metrics
                not_found_resp = await client.get("/api/v1/does-not-exist/random-id-12345")
                assert not_found_resp.status_code == 404
                assert not_found_resp.json()["code"] == "not_found"
                assert "detail" in not_found_resp.json()

                method_not_allowed_resp = await client.get("/api/v1/chat/stream")
                assert method_not_allowed_resp.status_code == 405
                assert method_not_allowed_resp.json()["code"] == "method_not_allowed"

                # Uppercase 32-hex X-Trace-Id is normalized to lowercase consistently
                upper_trace = "ABCDEF0123456789ABCDEF0123456789"
                trace_resp = await client.get("/health", headers={"X-Trace-Id": upper_trace})
                assert trace_resp.headers["x-trace-id"] == upper_trace.lower()

                metrics_resp = await client.get("/metrics")
                assert metrics_resp.status_code == 200
                assert "text/plain" in metrics_resp.headers["content-type"]
                assert "api_active_sse_connections 0.0" in metrics_resp.text
                assert 'path="/health"' in metrics_resp.text
                assert 'path="__unmatched__"' in metrics_resp.text
                assert "random-id-12345" not in metrics_resp.text

    async def test_global_error_handlers_pool_timeout_payload_too_large_and_dead_producer(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)

        @app.get("/_test/pool-timeout")
        async def _raise_pool_timeout() -> None:
            raise PoolTimeout("pool exhausted")

        @app.get("/_test/payload-too-large")
        async def _raise_payload_too_large() -> None:
            raise EventPayloadTooLargeError(actual_bytes=MAX_EVENT_PAYLOAD_BYTES + 10)

        class SelfCancellingGraph:
            async def astream(self, *_args: Any, **_kwargs: Any):
                if False:
                    yield {}
                raise asyncio.CancelledError("unexpected producer cancellation")

        async with app.router.lifespan_context(app):
            app.state.runtime.graph = SelfCancellingGraph()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                pool_resp = await client.get("/_test/pool-timeout")
                assert pool_resp.status_code == 503
                assert pool_resp.headers["retry-after"] == "5"
                assert pool_resp.json()["code"] == "db_pool_exhausted"

                size_resp = await client.get("/_test/payload-too-large")
                assert size_resp.status_code == 413
                assert size_resp.json()["code"] == "payload_too_large"

                # Unexpected child producer cancellation must emit stream_interrupted (not hang)
                dead_resp = await asyncio.wait_for(
                    client.post(
                        "/api/v1/chat/stream",
                        json={"thread_id": "dead-producer-thread", "message": "안녕"},
                    ),
                    timeout=2.0,
                )
                assert dead_resp.status_code == 200
                err_events = [data for name, data in parse_sse_events(dead_resp.text) if name == "error"]
                assert len(err_events) == 1
                assert err_events[0]["code"] == "stream_interrupted"
                assert err_events[0]["retryable"] is True
                assert await app.state.runtime.thread_lock.is_locked("dead-producer-thread") is False

                metrics_resp = await client.get("/metrics")
                assert "api_db_pool_exhausted_total 1.0" in metrics_resp.text

    async def test_sse_keepalive_no_frame_loss_malformed_source_skip_and_bounded_obs_shutdown(self) -> None:
        # 1. Verify RedisThreadLock register_script + NoScriptError automatic reload recovery
        evalsha_attempts = 0
        script_loads = 0

        class _ScriptReloadRedis:
            def register_script(self, script: str) -> Any:
                async def _exec(*, keys: list[str], args: list[str]) -> int:
                    nonlocal evalsha_attempts, script_loads
                    del keys, args
                    evalsha_attempts += 1
                    if evalsha_attempts == 1:
                        # Simulate EVALSHA NoScriptError -> SCRIPT LOAD -> retry EVALSHA
                        try:
                            raise NoScriptError("NOSCRIPT No matching script")
                        except NoScriptError:
                            script_loads += 1
                            return 1
                    return 1

                _ = script
                return _exec

        lock_with_reload = RedisThreadLock(client=_ScriptReloadRedis(), ttl_ms=30_000)
        lease = await lock_with_reload.try_acquire("t-noscript")
        assert lease is not None
        assert script_loads == 1
        assert await lock_with_reload.release(lease) is True

        # 2. Verify SSE emits `: keepalive\n\n` during idle pause WITHOUT losing tokens & skips malformed SourceItemPayload
        class _SlowAndMalformedSourceGraph:
            async def astream(self, *_args: Any, **_kwargs: Any):
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="첫번째 "), {"langgraph_node": "simple_answer"}),
                }
                # Exceed 0.05s keepalive interval so at least one `: keepalive\n\n` frame is emitted
                await asyncio.sleep(0.14)
                yield {
                    "type": "updates",
                    "data": {
                        "finalize_turn": {
                            "route": "ops_query",
                            "stop_reason": "completed",
                            "iteration_count": 1,
                            "sources": [
                                {
                                    "source_id": "bad:1",
                                    "source_type": "POLICY_DOC",
                                    "title": "깨진 항목",
                                    "score": "NaN-text",
                                },
                                {
                                    "source_id": "bad:nan",
                                    "source_type": "POLICY_DOC",
                                    "title": "NaN 점수",
                                    "score": "NaN",
                                },
                                {
                                    "source_id": "bad:inf",
                                    "source_type": "POLICY_DOC",
                                    "title": "Inf 점수",
                                    "score": float("inf"),
                                },
                                {
                                    "source_id": "policy:POL-OK:v1#c0",
                                    "source_type": "POLICY_DOC",
                                    "title": "정상 규정",
                                    "score": 0.91,
                                },
                            ],
                        }
                    },
                }
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="두번째"), {"langgraph_node": "simple_answer"}),
                }

        settings = OpsSettings(
            app_env="local",
            sse_keepalive_interval_sec=0.05,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        async with app.router.lifespan_context(app):
            app.state.runtime.graph = _SlowAndMalformedSourceGraph()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "keepalive-source-thread", "message": "테스트"},
                )
        assert resp.status_code == 200
        assert ": keepalive\n\n" in resp.text

        # Strict RFC 8259 JSON check on every SSE data frame (rejects NaN / Infinity)
        def _forbid_nonstandard_json(token: str) -> Any:
            raise AssertionError(f"Non-standard JSON token emitted in SSE frame: {token}")

        for raw_line in resp.text.splitlines():
            if raw_line.startswith("data: "):
                json.loads(raw_line[6:], parse_constant=_forbid_nonstandard_json)

        parsed = parse_sse_events(resp.text)
        tokens = "".join(data["content"] for name, data in parsed if name == "token")
        assert tokens == "첫번째 두번째"
        sources_events = [data for name, data in parsed if name == "sources"]
        assert len(sources_events) == 1
        assert [it["source_id"] for it in sources_events[0]["items"]] == ["policy:POL-OK:v1#c0"]
        assert any(name == "done" for name, _ in parsed)

        # 3. Verify run_bounded_obs_shutdown isolates hanging Langfuse shutdown in a daemon thread
        observed_daemon: list[bool] = []

        class _HangingObs:
            enabled = True

            def shutdown(self) -> None:
                observed_daemon.append(threading.current_thread().daemon)
                time.sleep(2.0)

        t0 = time.monotonic()
        completed = await run_bounded_obs_shutdown(_HangingObs(), timeout_sec=0.1)  # type: ignore[arg-type]
        elapsed = time.monotonic() - t0
        assert completed is False
        assert elapsed < 0.5
        assert observed_daemon == [True]

        # 4. Real Langfuse client against a blackhole TCP socket must exit without OTel atexit hang
        blackhole_probe = (
            "import asyncio, socket, threading, time\n"
            "from app.ops.config import OpsSettings\n"
            "from app.ops.observability import ObservabilityManager\n"
            "from app.ops.runtime import run_bounded_obs_shutdown\n"
            "srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "srv.bind(('127.0.0.1', 0))\n"
            "port = srv.getsockname()[1]\n"
            "srv.listen(8)\n"
            "held = []\n"
            "def _acc():\n"
            "    while True:\n"
            "        try:\n"
            "            held.append(srv.accept()[0])\n"
            "        except OSError:\n"
            "            break\n"
            "threading.Thread(target=_acc, daemon=True).start()\n"
            "async def run():\n"
            "    settings = OpsSettings(\n"
            "        langfuse_public_key='pk-lf-bh-test',\n"
            "        langfuse_secret_key='sk-lf-bh-test',\n"
            "        langfuse_base_url=f'http://127.0.0.1:{port}',\n"
            "    )\n"
            "    obs = ObservabilityManager(settings)\n"
            "    assert obs.enabled is True\n"
            "    with obs.trace_span(trace_id=obs.create_trace_id(), name='bh_span'):\n"
            "        pass\n"
            "    ok = await run_bounded_obs_shutdown(obs, timeout_sec=0.4)\n"
            "    assert ok is False\n"
            "    print(f'EXIT_MARK={time.time():.3f}', flush=True)\n"
            "asyncio.run(run())\n"
        )
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", blackhole_probe],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        exited_at = time.time()
        assert proc.returncode == 0, f"Blackhole shutdown probe failed:\n{proc.stdout}\n{proc.stderr}"
        mark_lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("EXIT_MARK=")]
        assert len(mark_lines) == 1
        post_async_hang = exited_at - float(mark_lines[0].split("=", 1)[1])
        assert post_async_hang < 1.5, f"OTel atexit hung for {post_async_hang:.2f}s after daemon timeout"

    async def test_chat_service_cancellation_under_anyio_cancel_scope_releases_lock_bounded(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _AsyncCountingLock(InMemoryThreadLock):
            def __init__(self) -> None:
                super().__init__()
                self.release_calls = 0

            async def release(self, lease: LockLease) -> bool:
                await asyncio.sleep(0.02)
                self.release_calls += 1
                return await super().release(lease)

        lock = _AsyncCountingLock()
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(thread_lock=lock, open_db_pool=False, open_redis=False)
        try:
            entered_stream_setup = asyncio.Event()

            async def _stalled_create_sse(*_args: Any, **_kwargs: Any) -> Any:
                entered_stream_setup.set()
                await asyncio.sleep(5.0)

            monkeypatch.setattr(chat_service_module, "create_sse_stream_response", _stalled_create_sse)

            service = ChatService(runtime)
            cancelled_observed = False

            async def _run_with_cancel() -> None:
                nonlocal cancelled_observed
                with anyio.CancelScope() as scope:

                    async def _cancel_after_lock() -> None:
                        await entered_stream_setup.wait()
                        scope.cancel()

                    canceller = asyncio.create_task(_cancel_after_lock())
                    try:
                        await service.start_stream(
                            ChatStreamRequest(thread_id="cancel-shield-thread", message="취소 테스트"),
                            user_id="EMP-001",
                        )
                    except asyncio.CancelledError:
                        cancelled_observed = True
                        raise
                    finally:
                        await canceller

            await _run_with_cancel()
            assert cancelled_observed is True
            assert lock.release_calls == 1
            assert await lock.is_locked("cancel-shield-thread") is False
        finally:
            await runtime.aclose()

    async def test_client_disconnect_shields_producer_teardown_before_releasing_lock(self) -> None:
        events: list[str] = []

        class _CleanupTrackingGraph:
            async def astream(self, *_args: Any, **_kwargs: Any) -> Any:
                events.append("producer:start")
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="chunk"), {"langgraph_node": "simple_answer"}),
                }
                try:
                    await asyncio.sleep(10.0)
                finally:
                    current = asyncio.current_task()
                    assert current is not None
                    events.append(f"producer:finally_start:cancelling={current.cancelling()}")
                    await asyncio.sleep(0.05)
                    events.append("producer:finally_done")

        class _OrderCheckingLock(InMemoryThreadLock):
            async def release(self, lease: LockLease) -> bool:
                events.append("lock:release")
                return await super().release(lease)

        lock = _OrderCheckingLock()
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(thread_lock=lock, open_db_pool=False, open_redis=False)
        runtime.graph = _CleanupTrackingGraph()
        try:
            lease = await lock.try_acquire("disconnect-order-thread")
            assert lease is not None
            response = await create_sse_stream_response(
                runtime=runtime,
                thread_id="disconnect-order-thread",
                user_id="EMP-001",
                lease=lease,
                graph_input={"messages": [HumanMessage(content="중단")]},
                span_name="chat_stream",
                turn_id="11111111-1111-1111-1111-111111111111",
                trace_id="0" * 32,
            )

            first_body_sent = asyncio.Event()

            async def _send(message: Any) -> None:
                if message.get("type") == "http.response.body" and message.get("body"):
                    first_body_sent.set()

            async def _receive() -> dict[str, Any]:
                await first_body_sent.wait()
                await asyncio.sleep(0.03)
                events.append("client:disconnect")
                return {"type": "http.disconnect"}

            await response(
                {"type": "http", "method": "POST", "path": "/api/v1/chat/stream"},
                _receive,
                _send,
            )
            assert "producer:finally_start:cancelling=1" in events
            assert "producer:finally_done" in events
            assert "lock:release" in events
            assert events.index("producer:finally_done") < events.index("lock:release")
            assert await lock.is_locked("disconnect-order-thread") is False
        finally:
            await runtime.aclose()

    async def test_resume_stream_cancellation_and_hanging_aclose_still_release_lock_bounded(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _AsyncCountingLock(InMemoryThreadLock):
            def __init__(self) -> None:
                super().__init__()
                self.release_calls = 0

            async def release(self, lease: LockLease) -> bool:
                await asyncio.sleep(0.02)
                self.release_calls += 1
                return await super().release(lease)

        class _FakePendingInterrupt:
            def __init__(self) -> None:
                self.value = {"approval_id": "approval-cancel-1"}

        class _FakeResumeSnapshot:
            def __init__(self) -> None:
                self.created_at = "2026-12-22T00:00:00Z"
                self.metadata = {"user_id": "EMP-001"}
                self.values = {
                    "route": "ops_query",
                    "iteration_count": 1,
                    "sources": [],
                    "turn_id": "22222222-2222-2222-2222-222222222222",
                    "messages": [HumanMessage(content="알림 발송")],
                }
                self.interrupts = (_FakePendingInterrupt(),)

        class _FakeResumeGraph:
            checkpointer = object()

            async def aget_state(self, _config: Any) -> Any:
                return _FakeResumeSnapshot()

        # 1. ChatService.resume_stream() under mid-flight anyio.CancelScope releases lock via shield=True
        lock = _AsyncCountingLock()
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(thread_lock=lock, open_db_pool=False, open_redis=False)
        runtime.graph = _FakeResumeGraph()
        try:
            entered_resume_setup = asyncio.Event()

            async def _stalled_create_sse(*_args: Any, **_kwargs: Any) -> Any:
                entered_resume_setup.set()
                await asyncio.sleep(5.0)

            monkeypatch.setattr(chat_service_module, "create_sse_stream_response", _stalled_create_sse)

            service = ChatService(runtime)
            cancelled_observed = False

            with anyio.CancelScope() as scope:

                async def _cancel_resume() -> None:
                    await entered_resume_setup.wait()
                    scope.cancel()

                canceller = asyncio.create_task(_cancel_resume())
                try:
                    await service.resume_stream(
                        ChatResumeRequest(
                            thread_id="resume-cancel-thread",
                            approval_id="approval-cancel-1",
                            decision="approve",
                        ),
                        user_id="EMP-001",
                    )
                except asyncio.CancelledError:
                    cancelled_observed = True
                    raise
                finally:
                    await canceller

            assert cancelled_observed is True
            assert lock.release_calls == 1
            assert await lock.is_locked("resume-cancel-thread") is False
        finally:
            await runtime.aclose()

        # 2. LockReleasingStreamingResponse with hanging body_iterator.aclose() still completes release_lock_bounded
        lock2 = _AsyncCountingLock()
        lease2 = await lock2.try_acquire("hanging-aclose-thread")
        assert lease2 is not None
        aclose_entered = asyncio.Event()

        class _HangingCloseBody:
            def __aiter__(self) -> _HangingCloseBody:
                return self

            async def __anext__(self) -> str:
                await asyncio.sleep(5.0)
                raise StopAsyncIteration

            async def aclose(self) -> None:
                aclose_entered.set()
                await asyncio.sleep(5.0)

        resp = LockReleasingStreamingResponse(
            _HangingCloseBody(),
            thread_lock=lock2,
            lease=lease2,
            close_timeout_sec=0.08,
            media_type="text/event-stream",
        )

        async def _noop_send(_message: Any) -> None:
            return None

        async def _disconnect_immediately() -> dict[str, Any]:
            await asyncio.sleep(0.02)
            return {"type": "http.disconnect"}

        started = time.monotonic()
        with anyio.CancelScope() as outer_scope:

            async def _cancel_outer() -> None:
                await aclose_entered.wait()
                outer_scope.cancel()

            outer_canceller = asyncio.create_task(_cancel_outer())
            try:
                await resp(
                    {"type": "http", "method": "POST", "path": "/api/v1/chat/stream"},
                    _disconnect_immediately,
                    _noop_send,
                )
            finally:
                await outer_canceller

        elapsed = time.monotonic() - started
        assert aclose_entered.is_set() is True
        assert elapsed < 1.0
        assert lock2.release_calls == 1
        assert await lock2.is_locked("hanging-aclose-thread") is False

    def test_translator_assistant_content_matches_streamed_tokens_and_suppresses_tool_turn_filler(self) -> None:
        translator = GraphStreamTranslator(
            thread_id="t-parity",
            initial_route="ops_query",
            initial_iterations=0,
            initial_sources=[],
            ttft_route_path="/api/v1/chat/stream",
            metrics=None,
        )
        # Intermediate tool-call chunk with filler text emits zero token frames
        tool_frames = translator.translate_part(
            {
                "type": "messages",
                "data": (
                    AIMessageChunk(
                        content="잠시만요, 조회해 보겠습니다.",
                        tool_call_chunks=[
                            {"name": "search_workspace_knowledge", "args": "{}", "id": "tc1", "index": 0}
                        ],
                    ),
                    {"langgraph_node": "agent_reasoner"},
                ),
            },
            start_ts=time.perf_counter(),
        )
        assert not any(f.startswith("event: token") for f in tool_frames)

        # Final answer tokens match assistant_content 1:1 even if finalize_turn carries a different fallback string
        answer_frames = translator.translate_part(
            {
                "type": "messages",
                "data": (
                    AIMessageChunk(content="팀 회식비는 1인당 월 50,000원입니다."),
                    {"langgraph_node": "agent_reasoner"},
                ),
            },
            start_ts=time.perf_counter(),
        )
        token_frames = [f for f in answer_frames if f.startswith("event: token")]
        assert len(token_frames) == 1
        translator.final_assistant_text = "다른 문자열"
        assert translator.assistant_content == "팀 회식비는 1인당 월 50,000원입니다."

        # When zero tokens were emitted, assistant_content falls back to final_assistant_text
        fallback_translator = GraphStreamTranslator(
            thread_id="t-fallback",
            initial_route="ops_query",
            initial_iterations=0,
            initial_sources=[],
            ttft_route_path="/api/v1/chat/stream",
            metrics=None,
        )
        fallback_translator.final_assistant_text = "폴백 응답"
        assert fallback_translator.assistant_content == "폴백 응답"
