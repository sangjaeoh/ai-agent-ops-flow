from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import anyio
import httpx
import pytest
from langchain_core.exceptions import IncompleteStreamError
from langchain_core.messages import (
    AIMessageChunk,
    HumanMessage,
    HumanMessageChunk,
    SystemMessage,
    ToolMessage,
)
from psycopg_pool import PoolTimeout
from starlette.requests import ClientDisconnect

from app.ops.api.chat import service as chat_service_module
from app.ops.api.chat import sse as sse_module
from app.ops.api.chat.agent.nodes.streaming import (
    STREAMABLE_NODES,
    extract_streamable_text,
    should_stream_chunk,
)
from app.ops.api.chat.agent.nodes.tool_execution import make_approval_id
from app.ops.api.chat.schemas import ChatResumeRequest, ChatStreamRequest
from app.ops.api.chat.service import ChatService
from app.ops.api.chat.sse import GraphStreamTranslator, create_sse_stream_response
from app.ops.api.chat.sse_protocol import LockReleasingStreamingResponse
from app.ops.api.core.auth import get_current_user
from app.ops.api.core.runtime import OpsRuntime
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.infra.locks import InMemoryThreadLock, LockLease
from app.ops.api.main import create_app
from app.ops.common.config import OpsSettings
from app.shared.contracts.events import MAX_EVENT_PAYLOAD_BYTES, EventPayloadTooLargeError
from app.shared.contracts.ids import new_uuidv7
from tests.helpers import FakeStreamingChatModel, parse_sse_events


def _make_user(
    *,
    user_key: str = "EMP-001",
    display_name: str = "김민수",
    role: ActorRole = ActorRole.MEMBER,
) -> CurrentUser:
    return CurrentUser(
        id=new_uuidv7(),
        user_key=user_key,
        display_name=display_name,
        actor_role=role,
        employee_id=new_uuidv7(),
        emp_code=user_key,
        employment_status=EmploymentStatus.ACTIVE,
    )


def _sample_audit_snapshot(*, source_id: str = "policy:POL-OK:v1#c0", title: str = "정상") -> dict[str, Any]:
    return {
        "source_id": source_id,
        "source_type": "POLICY_DOC",
        "source_key": "POL-OK",
        "source_version": 1,
        "chunk_index": 0,
        "title": title,
        "score": 0.91,
        "content_hash": "a" * 64,
    }


class TestStreamableNodesAndFiltering:
    def test_streamable_nodes_and_text_extraction_guards(self) -> None:
        chunk = AIMessageChunk(content="hello")
        assert STREAMABLE_NODES == frozenset({"agent_reasoner", "finalize_turn"})
        for blocked in ("prepare_turn", "execute_read_tools", "execute_write_tool", "intent_router", None):
            assert should_stream_chunk(blocked, chunk) == ""
        for allowed in ("agent_reasoner", "finalize_turn"):
            assert should_stream_chunk(allowed, chunk) == "hello"

        mixed = AIMessageChunk(
            content=[
                {"type": "thinking", "thinking": "HIDDEN_NATIVE", "signature": "sig"},
                {"type": "reasoning_content", "text": "HIDDEN_RC"},
                {"type": "redacted_thinking", "text": "HIDDEN_RT"},
                {"type": "thought", "text": "HIDDEN_TH"},
                {"type": "text", "text": "HIDDEN_FLAG", "thought": True},
                {"type": "tool_use", "name": "search_workspace_knowledge", "input": {}},
                {"reasoning_content": "rc", "text": "HIDDEN_UNTYPED"},
                {"type": "text", "text": "공개 "},
                {"type": "text", "text": "텍스트", "thinking": None, "reasoning_content": ""},
            ]
        )
        assert extract_streamable_text(mixed) == "공개 텍스트"

        assert (
            extract_streamable_text(
                AIMessageChunk(content="", tool_call_chunks=[{"name": "t", "args": "{}", "id": "1", "index": 0}])
            )
            == ""
        )
        assert (
            extract_streamable_text(
                AIMessageChunk(content="먼저 조회", tool_calls=[{"name": "t", "args": {}, "id": "1"}])
            )
            == ""
        )
        assert extract_streamable_text(AIMessageChunk(content="hidden", additional_kwargs={"thought": True})) == ""
        assert extract_streamable_text(ToolMessage(content="out", tool_call_id="1")) == ""
        assert extract_streamable_text(HumanMessageChunk(content="user")) == ""
        assert extract_streamable_text(SystemMessage(content="sys")) == ""

        long_id = "call_abc__thought__" + ("x" * 120)
        aid = make_approval_id("thread-42", long_id)
        assert aid == make_approval_id("thread-42", long_id)
        assert re.fullmatch(r"thread-42:[0-9a-f]{16}", aid)


class TestChatSseStreamingAndErrors:
    async def test_stream_emits_schema_aligned_frames_calls_trace_span_and_audits_without_route(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_chat = FakeStreamingChatModel(
            chunks=[
                AIMessageChunk(content=[{"type": "thinking", "text": "DO_NOT_LEAK_THINK"}]),
                AIMessageChunk(content=[{"type": "reasoning_content", "text": "DO_NOT_LEAK_RC"}]),
                AIMessageChunk(content=[{"type": "text", "text": "안녕하세요! "}]),
                AIMessageChunk(content=[{"type": "text", "text": "경비 규정을 안내합니다."}]),
            ]
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, chat_model=fake_chat),
            open_db_pool=False,
            open_redis=False,
        )
        user = _make_user(user_key="EMP-001")
        app.dependency_overrides[get_current_user] = lambda: user

        trace_calls: list[dict[str, Any]] = []
        audit_calls: list[dict[str, Any]] = []
        upsert_calls: list[dict[str, Any]] = []
        touch_calls: list[dict[str, Any]] = []

        async def _fake_upsert_thread(_session: Any, **kwargs: Any) -> bool:
            upsert_calls.append(kwargs)
            return True

        async def _fake_touch_thread(_session: Any, **kwargs: Any) -> bool:
            touch_calls.append(kwargs)
            return True

        async def _fake_insert_audit(_session: Any, **kwargs: Any) -> None:
            audit_calls.append(kwargs)

        async def _fake_get_owner(_session: Any, _thread_id: UUID) -> UUID | None:
            return None

        class _FakeTxCtx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class _FakeSession:
            def begin(self) -> _FakeTxCtx:
                return _FakeTxCtx()

        class _FakeSessionCtx:
            async def __aenter__(self) -> _FakeSession:
                return _FakeSession()

            async def __aexit__(self, *_args: Any) -> None:
                return None

        monkeypatch.setattr(chat_service_module, "get_chat_thread_owner", _fake_get_owner)
        monkeypatch.setattr(chat_service_module, "upsert_chat_thread", _fake_upsert_thread)
        monkeypatch.setattr(chat_service_module, "insert_chat_audit_log", _fake_insert_audit)
        monkeypatch.setattr(sse_module, "touch_chat_thread", _fake_touch_thread)
        monkeypatch.setattr(sse_module, "insert_chat_audit_log", _fake_insert_audit)

        async with app.router.lifespan_context(app):
            obs = app.state.runtime.observability

            @contextmanager
            def _spy_trace_span(**kwargs: Any) -> Any:
                trace_calls.append(kwargs)
                yield None

            obs.trace_span = _spy_trace_span  # type: ignore[method-assign]
            app.state.runtime.ops_session_factory = lambda: _FakeSessionCtx()  # type: ignore[assignment]

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"message": "경비 규정 알려줘"},
                    headers={"X-User-Id": "EMP-001"},
                )

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"
        assert "x-trace-id" in resp.headers

        events = parse_sse_events(resp.text)
        status_events = [data for name, data in events if name == "status"]
        assert status_events and all(set(s.keys()) == {"thread_id", "node"} for s in status_events)
        assert any(s["node"] == "agent_reasoner" for s in status_events)

        assert (
            "".join(data["content"] for name, data in events if name == "token")
            == "안녕하세요! 경비 규정을 안내합니다."
        )
        assert "DO_NOT_LEAK_THINK" not in resp.text and "DO_NOT_LEAK_RC" not in resp.text

        done_events = [data for name, data in events if name == "done"]
        assert len(done_events) == 1
        done = done_events[0]
        assert set(done.keys()) == {"thread_id", "trace_id", "stop_reason", "iterations", "latency_ms"}
        done_thread_uuid = UUID(done["thread_id"])
        assert done_thread_uuid.version == 7
        assert re.fullmatch(r"[0-9a-f]{32}", done["trace_id"])
        assert done["stop_reason"] == "completed"

        assert len(trace_calls) == 1
        assert trace_calls[0]["name"] == "chat_stream"
        assert trace_calls[0]["user_id"] == str(user.id)
        assert trace_calls[0]["metadata"]["user_key"] == "EMP-001"
        assert trace_calls[0]["session_id"] == done["thread_id"]
        assert upsert_calls == [{"thread_id": done_thread_uuid, "user_id": user.id, "title": "경비 규정 알려줘"}]
        assert touch_calls == [{"thread_id": done_thread_uuid, "user_id": user.id}]
        assert len(audit_calls) == 2
        assert all("route" not in call for call in audit_calls)

    @pytest.mark.parametrize("fail_on", ["start", "mid_stream"])
    async def test_asgi_24_disconnect_oserror_releases_thread_lock_once(self, fail_on: str) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_chat = FakeStreamingChatModel(
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "chunk-a "}]),
                AIMessageChunk(content=[{"type": "text", "text": "chunk-b"}]),
            ]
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
            model_router=ModelRouter(settings, chat_model=fake_chat),
            thread_lock=counting_lock,
            open_db_pool=False,
            open_redis=False,
        )
        user = _make_user(user_key="EMP-001")
        app.dependency_overrides[get_current_user] = lambda: user

        thread_id = str(new_uuidv7())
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
            "headers": [(b"content-type", b"application/json"), (b"x-user-id", b"EMP-001")],
            "client": ("127.0.0.1", 12345),
            "server": ("test", 80),
        }

        async with app.router.lifespan_context(app):
            with pytest.raises(ClientDisconnect):
                await app(scope, receive, send)
            assert await counting_lock.is_locked(thread_id) is False
            assert counting_lock.release_calls == 1
            assert app.state.runtime.metrics.active_sse_connections._value.get() == 0.0

    async def test_error_mapping_and_keepalive_strict_json_with_malformed_sources(self) -> None:
        user = _make_user(user_key="EMP-001")
        empty_key = OpsSettings(
            _env_file=None, app_env="local", litellm_master_key="", langfuse_public_key="", langfuse_secret_key=""
        )
        cfg_app = create_app(settings=empty_key, open_db_pool=False, open_redis=False)
        cfg_app.dependency_overrides[get_current_user] = lambda: user
        async with cfg_app.router.lifespan_context(cfg_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=cfg_app), base_url="http://test") as client:
                cfg_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": str(new_uuidv7()), "message": "안녕"},
                )
            assert [d for n, d in parse_sse_events(cfg_resp.text) if n == "error"] == [
                {
                    "code": "configuration_error",
                    "message": "LITELLM_MASTER_KEY is not configured.",
                    "retryable": False,
                    "partial": False,
                }
            ]

        eof_model = FakeStreamingChatModel(
            chunks=[AIMessageChunk(content=[{"type": "text", "text": "부분"}])],
            raise_after_chunks=IncompleteStreamError("no finish"),
        )
        eof_app = create_app(
            settings=empty_key,
            model_router=ModelRouter(empty_key, chat_model=eof_model),
            open_db_pool=False,
            open_redis=False,
        )
        eof_app.dependency_overrides[get_current_user] = lambda: user
        async with eof_app.router.lifespan_context(eof_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=eof_app), base_url="http://test") as client:
                eof_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": str(new_uuidv7()), "message": "안녕"},
                )
            eof_errs = [d for n, d in parse_sse_events(eof_resp.text) if n == "error"]
            assert (
                eof_errs[0]["code"] == "stream_interrupted"
                and eof_errs[0]["retryable"] is True
                and eof_errs[0]["partial"] is True
            )

        rt_model = FakeStreamingChatModel(raise_on_call=RuntimeError("INTERNAL_SECRET_STACK"))
        rt_app = create_app(
            settings=empty_key,
            model_router=ModelRouter(empty_key, chat_model=rt_model),
            open_db_pool=False,
            open_redis=False,
        )
        rt_app.dependency_overrides[get_current_user] = lambda: user
        async with rt_app.router.lifespan_context(rt_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rt_app), base_url="http://test") as client:
                rt_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": str(new_uuidv7()), "message": "안녕"},
                )
            rt_errs = [d for n, d in parse_sse_events(rt_resp.text) if n == "error"]
            assert rt_errs[0]["code"] == "stream_error" and "INTERNAL_SECRET_STACK" not in rt_resp.text

        # Keepalive + malformed sources skipped + strict RFC 8259 JSON + 8-field audit -> 4-field SSE projection
        class _SlowMalformedGraph:
            async def astream(self, *_args: Any, **_kwargs: Any):
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="첫번째 "), {"langgraph_node": "agent_reasoner"}),
                }
                await asyncio.sleep(0.14)
                yield {
                    "type": "updates",
                    "data": {
                        "finalize_turn": {
                            "stop_reason": "completed",
                            "iteration_count": 1,
                            "sources": [
                                {
                                    "source_id": "bad:nan",
                                    "source_type": "POLICY_DOC",
                                    "source_key": "BAD",
                                    "source_version": 1,
                                    "chunk_index": 0,
                                    "title": "bad",
                                    "score": float("nan"),
                                    "content_hash": "b" * 64,
                                },
                                _sample_audit_snapshot(),
                            ],
                        }
                    },
                }
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="두번째"), {"langgraph_node": "agent_reasoner"}),
                }

        ka_settings = OpsSettings(
            _env_file=None,
            app_env="local",
            sse_keepalive_interval_sec=0.05,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        ka_app = create_app(settings=ka_settings, open_db_pool=False, open_redis=False)
        ka_app.dependency_overrides[get_current_user] = lambda: user
        async with ka_app.router.lifespan_context(ka_app):
            ka_app.state.runtime.graph = _SlowMalformedGraph()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ka_app), base_url="http://test") as client:
                ka_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": str(new_uuidv7()), "message": "테스트"},
                )
        assert ": keepalive\n\n" in ka_resp.text
        for line in ka_resp.text.splitlines():
            if line.startswith("data: "):
                json.loads(line[6:], parse_constant=lambda tok: (_ for _ in ()).throw(AssertionError(tok)))
        parsed = parse_sse_events(ka_resp.text)
        assert "".join(d["content"] for n, d in parsed if n == "token") == "첫번째 두번째"
        src_events = [d["items"] for n, d in parsed if n == "sources"]
        assert len(src_events) == 1
        assert src_events[0] == [
            {
                "source_id": "policy:POL-OK:v1#c0",
                "source_type": "POLICY_DOC",
                "title": "정상",
                "score": 0.91,
            }
        ]

    async def test_pool_timeout_payload_too_large_and_cancellation_lock_release(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)

        @app.get("/_test/pool-timeout")
        async def _raise_pool_timeout() -> None:
            raise PoolTimeout("pool exhausted")

        @app.get("/_test/payload-too-large")
        async def _raise_payload_too_large() -> None:
            raise EventPayloadTooLargeError(actual_bytes=MAX_EVENT_PAYLOAD_BYTES + 10)

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/_test/pool-timeout")).status_code == 503
                assert (await client.get("/_test/payload-too-large")).status_code == 413

        # Client disconnect shields producer teardown before releasing lock; resume cancellation releases lock
        events: list[str] = []

        class _CleanupGraph:
            async def astream(self, *_a: Any, **_k: Any):
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="chunk"), {"langgraph_node": "agent_reasoner"}),
                }
                try:
                    await asyncio.sleep(10.0)
                finally:
                    await asyncio.sleep(0.03)
                    events.append("producer:finally_done")

        class _OrderLock(InMemoryThreadLock):
            async def release(self, lease: LockLease) -> bool:
                events.append("lock:release")
                return await super().release(lease)

        lock = _OrderLock()
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(thread_lock=lock, open_db_pool=False, open_redis=False)
        runtime.graph = _CleanupGraph()
        user = _make_user(user_key="EMP-001")
        disc_tid = str(new_uuidv7())
        try:
            lease = await lock.try_acquire(disc_tid)
            assert lease is not None
            resp = await create_sse_stream_response(
                runtime=runtime,
                thread_id=disc_tid,
                user_id=str(user.id),
                user_key=user.user_key,
                emp_code=user.emp_code,
                employment_status=user.employment_status,
                lease=lease,
                graph_input={"messages": [HumanMessage(content="중단")]},
                span_name="chat_stream",
                turn_id=str(new_uuidv7()),
                trace_id="0" * 32,
            )
            first_sent = asyncio.Event()

            async def _send(msg: Any) -> None:
                if msg.get("type") == "http.response.body" and msg.get("body"):
                    first_sent.set()

            async def _recv() -> dict[str, Any]:
                await first_sent.wait()
                return {"type": "http.disconnect"}

            await resp({"type": "http", "method": "POST", "path": "/api/v1/chat/stream"}, _recv, _send)
            assert events.index("producer:finally_done") < events.index("lock:release")
        finally:
            await runtime.aclose()

        # Resume cancellation under anyio.CancelScope releases lock cleanly
        resume_tid = new_uuidv7()

        class _FakeInterrupt:
            def __init__(self) -> None:
                self.value = {"approval_id": "aid-1"}

        class _FakeSnap:
            created_at = "2026-12-22T00:00:00Z"

            def __init__(self) -> None:
                self.metadata = {"user_id": str(user.id)}
                self.values = {
                    "iteration_count": 1,
                    "sources": [],
                    "turn_id": str(new_uuidv7()),
                    "messages": [HumanMessage(content="알림")],
                }
                self.interrupts = (_FakeInterrupt(),)

        class _FakeResumeGraph:
            checkpointer = object()

            async def aget_state(self, _cfg: Any) -> Any:
                return _FakeSnap()

        rt2 = OpsRuntime(settings=settings)
        await rt2.startup(thread_lock=InMemoryThreadLock(), open_db_pool=False, open_redis=False)
        rt2.graph = _FakeResumeGraph()
        try:
            entered = asyncio.Event()

            async def _stalled_sse(*_a: Any, **_k: Any) -> Any:
                entered.set()
                await asyncio.sleep(5.0)

            monkeypatch.setattr(chat_service_module, "create_sse_stream_response", _stalled_sse)
            svc = ChatService(rt2)
            with anyio.CancelScope() as scope:

                async def _cancel() -> None:
                    await entered.wait()
                    scope.cancel()

                t = asyncio.create_task(_cancel())
                try:
                    await svc.resume_stream(
                        ChatResumeRequest(thread_id=resume_tid, approval_id="aid-1", decision="approve"),
                        user=user,
                    )
                except asyncio.CancelledError:
                    pass
                finally:
                    await t
            assert await rt2.require_thread_lock().is_locked(str(resume_tid)) is False
        finally:
            await rt2.aclose()

    def test_translator_assistant_content_parity_and_lock_close_timeout(self) -> None:
        translator = GraphStreamTranslator(
            thread_id=str(new_uuidv7()),
            initial_iterations=0,
            initial_sources=[],
            ttft_route_path="/api/v1/chat/stream",
            metrics=None,
        )
        tool_frames = translator.translate_part(
            {
                "type": "messages",
                "data": (
                    AIMessageChunk(
                        content="잠시만요", tool_call_chunks=[{"name": "search", "args": "{}", "id": "tc1", "index": 0}]
                    ),
                    {"langgraph_node": "agent_reasoner"},
                ),
            },
            start_ts=time.perf_counter(),
        )
        assert not any(f.startswith("event: token") for f in tool_frames)

        translator.translate_part(
            {"type": "messages", "data": (AIMessageChunk(content="최종 답변"), {"langgraph_node": "agent_reasoner"})},
            start_ts=time.perf_counter(),
        )
        translator.final_assistant_text = "다른 문자열"
        assert translator.assistant_content == "최종 답변"
        assert LockReleasingStreamingResponse is not None

    async def test_rag_sync_status_service_releases_db_before_http_and_fails_open(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.ops.api.infra.retrieval_client import RetrievalServiceUnavailableError
        from app.ops.api.rag import service as rag_service_module
        from app.ops.api.rag.service import get_rag_sync_status

        events: list[str] = []

        class _SessionCtx:
            async def __aenter__(self) -> object:
                events.append("db:enter")
                return object()

            async def __aexit__(self, *_args: Any) -> None:
                events.append("db:exit")

        async def _fake_outbox_summary(_session: Any) -> dict[str, int]:
            events.append("db:query")
            return {"outbox_pending": 2, "outbox_publishing": 1, "outbox_dead_letter": 0}

        class _FailingRetrievalClient:
            async def get_sync_status(self, *, status_filter: str = "all", page: int = 1, size: int = 20) -> Any:
                events.append(f"http:call:{status_filter}:{page}:{size}")
                raise RetrievalServiceUnavailableError("retrieval down")

        monkeypatch.setattr(rag_service_module, "get_ops_outbox_summary", _fake_outbox_summary)

        resp_none = await get_rag_sync_status(
            session_factory=lambda: _SessionCtx(),  # type: ignore[arg-type]
            retrieval_client=None,
            page=1,
            size=10,
        )
        assert resp_none.knowledge_status == "unavailable"
        assert resp_none.outbox_pending == 2
        assert resp_none.outbox_publishing == 1
        assert resp_none.worker_counts is None
        assert resp_none.serving_counts is None
        assert resp_none.items == []
        assert resp_none.total_items == 0

        events.clear()
        resp_fail = await get_rag_sync_status(
            session_factory=lambda: _SessionCtx(),  # type: ignore[arg-type]
            retrieval_client=_FailingRetrievalClient(),  # type: ignore[arg-type]
            status_filter="issues",
            page=2,
            size=15,
        )
        assert resp_fail.knowledge_status == "unavailable"
        assert resp_fail.outbox_pending == 2
        assert resp_fail.serving_counts is None
        assert events == ["db:enter", "db:query", "db:exit", "http:call:issues:2:15"]

    async def test_chat_service_get_history_maps_orm_rows_to_dto(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import UTC, datetime
        from types import SimpleNamespace

        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(open_db_pool=False, open_redis=False)
        user = _make_user(user_key="EMP-001")
        tid = new_uuidv7()
        turn_uuid = new_uuidv7()
        try:

            class _SessionCtx:
                async def __aenter__(self) -> object:
                    return object()

                async def __aexit__(self, *_args: Any) -> None:
                    return None

            created = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
            snap_dict = _sample_audit_snapshot(source_id="policy:POL-EXPENSE:v1#c0", title="경비 규정")
            fake_rows = [
                SimpleNamespace(
                    id=new_uuidv7(),
                    turn_id=turn_uuid,
                    role="user",
                    content="경비 규정 알려줘",
                    trace_id="a" * 32,
                    sources_json=[],
                    latency_ms=None,
                    created_at=created,
                ),
                SimpleNamespace(
                    id=new_uuidv7(),
                    turn_id=turn_uuid,
                    role="assistant",
                    content="1인당 5만원입니다.",
                    trace_id="a" * 32,
                    sources_json=[snap_dict],
                    latency_ms=420,
                    created_at=created,
                ),
            ]

            async def _fake_owner(_session: Any, _thread_id: UUID) -> UUID | None:
                return user.id

            async def _fake_history(
                _session: Any,
                _thread_id: UUID,
                *,
                limit: int = 100,
                cursor: Any = None,
            ) -> tuple[list[Any], Any, bool]:
                del limit, cursor
                return fake_rows, None, False

            monkeypatch.setattr(chat_service_module, "get_chat_thread_owner", _fake_owner)
            monkeypatch.setattr(chat_service_module, "list_chat_history", _fake_history)
            runtime.ops_session_factory = lambda: _SessionCtx()  # type: ignore[assignment]

            history = await ChatService(runtime).get_history(tid, user=user)
            assert history.thread_id == str(tid)
            assert len(history.items) == 2
            assert history.items[0].role == "user"
            assert history.items[0].content == "경비 규정 알려줘"
            assert not hasattr(history.items[0], "route")
            assert history.items[1].role == "assistant"
            assert history.items[1].latency_ms == 420
            assert [s.model_dump() for s in history.items[1].sources_json] == [snap_dict]
        finally:
            await runtime.aclose()

    def test_normalize_chat_thread_title_boundaries(self) -> None:
        from app.ops.api.chat.repository import CHAT_THREAD_TITLE_MAX_CHARS, normalize_chat_thread_title

        assert CHAT_THREAD_TITLE_MAX_CHARS == 120
        assert normalize_chat_thread_title("  안녕\n\t   하세요  ", fallback="th-1") == "안녕 하세요"
        assert normalize_chat_thread_title("a" * 119 + " " + "b" * 10, fallback="th-1") == "a" * 119
        assert len(normalize_chat_thread_title("가" * 150, fallback="th-1")) == 120
        assert normalize_chat_thread_title("   \n\t  ", fallback="  th-fallback  ") == "th-fallback"
        assert normalize_chat_thread_title("   ", fallback="   ") == "새 대화"

    async def test_chat_service_list_threads_maps_dto_and_fails_closed_503(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from app.shared.http.errors import ApiError

        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(open_db_pool=False, open_redis=False)
        user = _make_user(user_key="EMP-001")
        latest_tid = new_uuidv7()
        try:
            with pytest.raises(ApiError) as exc_info:
                await ChatService(runtime).list_threads(user=user, limit=20)
            assert exc_info.value.status_code == 503
            assert exc_info.value.code == "service_unavailable"

            class _SessionCtx:
                async def __aenter__(self) -> object:
                    return object()

                async def __aexit__(self, *_args: Any) -> None:
                    return None

            created = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
            updated = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)
            captured: dict[str, Any] = {}

            async def _fake_list_threads(
                _session: Any,
                *,
                user_id: UUID,
                limit: int,
                cursor: Any = None,
            ) -> tuple[list[Any], bool]:
                captured["user_id"] = user_id
                captured["limit"] = limit
                captured["cursor"] = cursor
                return (
                    [
                        SimpleNamespace(
                            id=latest_tid,
                            title="연차 규정 질문",
                            created_at=created,
                            updated_at=updated,
                        )
                    ],
                    False,
                )

            monkeypatch.setattr(chat_service_module, "list_chat_threads", _fake_list_threads)
            runtime.ops_session_factory = lambda: _SessionCtx()  # type: ignore[assignment]

            resp = await ChatService(runtime).list_threads(user=user, limit=15)
            assert captured == {"user_id": user.id, "limit": 15, "cursor": None}
            assert resp.has_more is False
            assert resp.next_cursor is None
            assert len(resp.items) == 1
            assert resp.items[0].thread_id == str(latest_tid)
            assert resp.items[0].title == "연차 규정 질문"
            assert resp.items[0].created_at == created
            assert resp.items[0].updated_at == updated
        finally:
            await runtime.aclose()

    async def test_start_stream_upsert_conflict_raises_403_without_audit_and_releases_lock(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.shared.http.errors import ApiError

        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        lock = InMemoryThreadLock()
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(thread_lock=lock, open_db_pool=False, open_redis=False)
        user = _make_user(user_key="EMP-002", role=ActorRole.OPERATOR)
        race_tid = new_uuidv7()
        try:
            audit_called = False

            class _FakeTxCtx:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *_args: Any) -> None:
                    return None

            class _FakeSession:
                def begin(self) -> _FakeTxCtx:
                    return _FakeTxCtx()

            class _FakeSessionCtx:
                async def __aenter__(self) -> _FakeSession:
                    return _FakeSession()

                async def __aexit__(self, *_args: Any) -> None:
                    return None

            async def _fake_owner(_session: Any, _thread_id: UUID) -> UUID | None:
                return None

            async def _fake_upsert_conflict(_session: Any, **_kwargs: Any) -> bool:
                return False

            async def _spy_insert_audit(_session: Any, **_kwargs: Any) -> None:
                nonlocal audit_called
                audit_called = True

            monkeypatch.setattr(chat_service_module, "get_chat_thread_owner", _fake_owner)
            monkeypatch.setattr(chat_service_module, "upsert_chat_thread", _fake_upsert_conflict)
            monkeypatch.setattr(chat_service_module, "insert_chat_audit_log", _spy_insert_audit)
            runtime.ops_session_factory = lambda: _FakeSessionCtx()  # type: ignore[assignment]

            with pytest.raises(ApiError) as exc_info:
                await ChatService(runtime).start_stream(
                    ChatStreamRequest(thread_id=race_tid, message="충돌 시도"),
                    user=user,
                )
            assert exc_info.value.status_code == 403
            assert exc_info.value.code == "forbidden"
            assert audit_called is False
            assert await lock.is_locked(str(race_tid)) is False
        finally:
            await runtime.aclose()

    async def test_resume_stream_extracts_checkpoint_title_blocks_403_and_skips_upsert_on_409(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.shared.http.errors import ApiError

        user = _make_user(user_key="EMP-001")
        resume_tid = new_uuidv7()

        class _FakeInterrupt:
            def __init__(self, approval_id: str) -> None:
                self.value = {"approval_id": approval_id}

        class _FakeSnap:
            created_at = "2026-12-24T00:00:00Z"

            def __init__(self, messages: list[Any], approval_id: str = "aid-ok") -> None:
                self.metadata = {"user_id": str(user.id)}
                self.values = {
                    "iteration_count": 1,
                    "sources": [],
                    "turn_id": str(new_uuidv7()),
                    "messages": messages,
                }
                self.interrupts = (_FakeInterrupt(approval_id),)

        class _FakeResumeGraph:
            checkpointer = object()

            def __init__(self, snap: _FakeSnap) -> None:
                self._snap = snap

            async def aget_state(self, _cfg: Any) -> Any:
                return self._snap

        class _FakeTxCtx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class _FakeSession:
            def begin(self) -> _FakeTxCtx:
                return _FakeTxCtx()

        class _FakeSessionCtx:
            async def __aenter__(self) -> _FakeSession:
                return _FakeSession()

            async def __aexit__(self, *_args: Any) -> None:
                return None

        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        lock = InMemoryThreadLock()
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(thread_lock=lock, open_db_pool=False, open_redis=False)
        try:
            upsert_calls: list[dict[str, Any]] = []
            upsert_result = True

            async def _fake_owner(_session: Any, _thread_id: UUID) -> UUID | None:
                return user.id

            async def _fake_upsert(_session: Any, **kwargs: Any) -> bool:
                upsert_calls.append(kwargs)
                return upsert_result

            async def _fake_sse(**kwargs: Any) -> Any:
                await lock.release(kwargs["lease"])
                return "ok-sse"

            monkeypatch.setattr(chat_service_module, "get_chat_thread_owner", _fake_owner)
            monkeypatch.setattr(chat_service_module, "upsert_chat_thread", _fake_upsert)
            monkeypatch.setattr(chat_service_module, "create_sse_stream_response", _fake_sse)
            runtime.ops_session_factory = lambda: _FakeSessionCtx()  # type: ignore[assignment]
            runtime.graph = _FakeResumeGraph(
                _FakeSnap(
                    messages=[
                        HumanMessage(content="   "),
                        HumanMessage(content=[{"type": "text", "text": "  연차 확인 후\n알림 발송  "}]),
                    ]
                )
            )
            svc = ChatService(runtime)

            # 1. Wrong approval_id -> 409 and MUST NOT call upsert_chat_thread
            with pytest.raises(ApiError) as conflict_exc:
                await svc.resume_stream(
                    ChatResumeRequest(thread_id=resume_tid, approval_id="aid-wrong", decision="approve"),
                    user=user,
                )
            assert conflict_exc.value.status_code == 409
            assert upsert_calls == []
            assert await lock.is_locked(str(resume_tid)) is False

            # 2. Valid resume -> extracts normalized first non-blank HumanMessage title
            res = await svc.resume_stream(
                ChatResumeRequest(thread_id=resume_tid, approval_id="aid-ok", decision="approve"),
                user=user,
            )
            assert res == "ok-sse"
            assert upsert_calls == [{"thread_id": resume_tid, "user_id": user.id, "title": "연차 확인 후 알림 발송"}]
            assert await lock.is_locked(str(resume_tid)) is False

            # 3. Ownership conflict inside upsert -> 403 and releases lock
            upsert_result = False
            with pytest.raises(ApiError) as forbidden_exc:
                await svc.resume_stream(
                    ChatResumeRequest(thread_id=resume_tid, approval_id="aid-ok", decision="approve"),
                    user=user,
                )
            assert forbidden_exc.value.status_code == 403
            assert forbidden_exc.value.code == "forbidden"
            assert await lock.is_locked(str(resume_tid)) is False
        finally:
            await runtime.aclose()

    async def test_persist_assistant_audit_log_fails_closed_when_touch_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        call_order: list[str] = []

        class _FakeTxCtx:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_args: Any) -> None:
                return None

        class _FakeSession:
            def begin(self) -> _FakeTxCtx:
                return _FakeTxCtx()

        class _FakeSessionCtx:
            async def __aenter__(self) -> _FakeSession:
                return _FakeSession()

            async def __aexit__(self, *_args: Any) -> None:
                return None

        async def _fake_touch_false(_session: Any, **_kwargs: Any) -> bool:
            call_order.append("touch")
            return False

        async def _spy_insert_audit(_session: Any, **_kwargs: Any) -> None:
            call_order.append("insert")

        monkeypatch.setattr(sse_module, "touch_chat_thread", _fake_touch_false)
        monkeypatch.setattr(sse_module, "insert_chat_audit_log", _spy_insert_audit)

        err_frame = await sse_module._persist_assistant_audit_log(
            lambda: _FakeSessionCtx(),  # type: ignore[arg-type]
            thread_id=str(new_uuidv7()),
            turn_id=str(new_uuidv7()),
            user_id=str(new_uuidv7()),
            content="답변",
            trace_id="a" * 32,
            sources_json=[],
            latency_ms=100,
            has_emitted_tokens=True,
            metrics=None,
        )
        assert call_order == ["touch"]
        assert err_frame is not None
        parsed = parse_sse_events(err_frame)
        assert parsed == [
            (
                "error",
                {
                    "code": "stream_error",
                    "message": "Failed to persist chat audit log.",
                    "retryable": False,
                    "partial": True,
                },
            )
        ]
