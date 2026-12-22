from __future__ import annotations

import asyncio
import re
import signal
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.knowledge.api.main import RetrievalRuntime
from app.knowledge.config import RetrievalSettings
from app.ops import observability as obs_module
from app.ops import runtime as ops_runtime_module
from app.ops.agent.graph import AgentContext, build_ops_graph
from app.ops.config import OpsSettings
from app.ops.errors import ApiError
from app.ops.llm import ModelRouter
from app.ops.main import create_app
from app.ops.observability import LiteLLMAwareCallbackHandler, ObservabilityManager
from app.ops.runtime import OpsRuntime
from app.ops.server import DrainingUvicornServer, create_server
from tests.conftest import FakeStreamingChatModel
from tests.helpers import parse_sse_events


class TestObservabilityManager:
    def test_noop_mode_when_langfuse_keys_missing(self) -> None:
        settings = OpsSettings(langfuse_public_key="", langfuse_secret_key="")
        obs = ObservabilityManager(settings)
        assert obs.enabled is False
        trace_id = obs.create_trace_id()
        assert re.fullmatch(r"[0-9a-f]{32}", trace_id)
        assert obs.create_callback_handler() is None
        with obs.trace_span(trace_id=trace_id, name="test") as span:
            assert span is None
        obs.flush()

    def test_fail_open_when_langfuse_init_and_trace_id_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class BrokenLangfuse:
            def __init__(self, **_kwargs: Any) -> None:
                raise ConnectionError("langfuse endpoint unreachable")

            @staticmethod
            def create_trace_id() -> str:
                raise RuntimeError("trace id helper failed")

        monkeypatch.setattr(obs_module, "Langfuse", BrokenLangfuse)
        settings = OpsSettings(
            langfuse_public_key="pk-test",
            langfuse_secret_key="sk-test",
            langfuse_base_url="https://langfuse.invalid",
        )
        obs = ObservabilityManager(settings)
        assert obs.enabled is False
        assert obs.create_callback_handler() is None
        assert re.fullmatch(r"[0-9a-f]{32}", obs.create_trace_id())

    def test_enabled_mode_returns_litellm_aware_callback_and_flushes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        flushed = False
        fake_span_obj = object()
        fake_callback_obj = object()

        class FakeLangfuse:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            @staticmethod
            def create_trace_id() -> str:
                return "0123456789abcdef0123456789abcdef"

            @contextmanager
            def start_as_current_observation(self, **_kwargs: Any):
                yield fake_span_obj

            def flush(self) -> None:
                nonlocal flushed
                flushed = True

        @contextmanager
        def fake_propagate_attributes(**_kwargs: Any):
            yield

        monkeypatch.setattr(obs_module, "Langfuse", FakeLangfuse)
        monkeypatch.setattr(obs_module, "propagate_attributes", fake_propagate_attributes)
        monkeypatch.setattr(obs_module, "LiteLLMAwareCallbackHandler", lambda **_kw: fake_callback_obj)

        obs = ObservabilityManager(OpsSettings(langfuse_public_key="pk-live", langfuse_secret_key="sk-live"))
        assert obs.enabled is True
        assert obs.create_callback_handler() is fake_callback_obj
        with obs.trace_span(trace_id="0123456789abcdef0123456789abcdef", name="chat_stream") as span:
            assert span is fake_span_obj
        obs.flush()
        assert flushed is True

    async def test_real_langfuse_sdk_span_hierarchy_with_in_memory_exporter(self) -> None:
        exporter = InMemorySpanExporter()
        client = Langfuse(
            public_key="pk-in-memory-test",
            secret_key="sk-in-memory-test",
            span_exporter=exporter,
        )
        try:
            settings = OpsSettings(langfuse_public_key="", langfuse_secret_key="")
            obs = ObservabilityManager(settings)
            obs._client = client
            obs._public_key = "pk-in-memory-test"
            obs._enabled = True

            trace_id = obs.create_trace_id()
            fake_fast = FakeStreamingChatModel(route_result="simple")
            graph = build_ops_graph(ModelRouter(settings, fast_model=fake_fast, main_model=fake_fast))

            with obs.trace_span(
                trace_id=trace_id,
                name="chat_stream",
                user_id="EMP-001",
                session_id="otel-thread-1",
                metadata={"version": "v4.0"},
            ):
                cb = obs.create_callback_handler()
                assert isinstance(cb, LiteLLMAwareCallbackHandler)
                async for _part in graph.astream(
                    {"messages": [HumanMessage(content="안녕")]},
                    config={"callbacks": [cb]},
                    context=AgentContext(
                        user_id="EMP-001",
                        thread_id="otel-thread-1",
                        trace_id=trace_id,
                        compression_enabled=False,
                    ),
                    stream_mode=["messages", "updates"],
                    version="v2",
                ):
                    pass

            obs.flush()
            spans = exporter.get_finished_spans()
            assert len(spans) >= 2
            span_names = {s.name for s in spans}
            assert "chat_stream" in span_names
            assert "simple_answer" in span_names
            for span in spans:
                assert format(span.context.trace_id, "032x") == trace_id
                assert span.attributes.get("user.id") == "EMP-001"
                assert span.attributes.get("session.id") == "otel-thread-1"
        finally:
            client.shutdown()


class TestGracefulShutdownAndLifespan:
    async def test_draining_rejects_new_streams_and_sse_cancel_event_emits_server_shutdown(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            chunk_delay=0.15,
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "first "}]),
                AIMessageChunk(content=[{"type": "text", "text": "second"}]),
            ],
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fake_fast, main_model=fake_fast),
            open_db_pool=False,
            open_redis=False,
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Active stream interrupted by sse_cancel_event -> server_shutdown error
                async def trigger_cancel() -> None:
                    await asyncio.sleep(0.18)
                    app.state.runtime.sse_cancel_event.set()

                canceler = asyncio.create_task(trigger_cancel())
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "shutdown-thread", "message": "안녕"},
                )
                await canceler

                events = parse_sse_events(resp.text)
                err_events = [data for name, data in events if name == "error"]
                assert len(err_events) == 1
                assert err_events[0]["code"] == "server_shutdown"
                assert err_events[0]["retryable"] is True
                assert err_events[0]["partial"] is True
                assert await app.state.runtime.thread_lock.is_locked("shutdown-thread") is False

                # 2. When is_draining=True, new chat streams get 503 server_draining and /ready returns 503
                app.state.runtime.is_draining = True
                draining_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "new-thread", "message": "안녕"},
                )
                assert draining_resp.status_code == 503
                assert draining_resp.headers["retry-after"] == "5"
                assert draining_resp.json()["code"] == "server_draining"

                ready_resp = await client.get("/ready")
                assert ready_resp.status_code == 503
                assert ready_resp.json()["draining"] is True

    async def test_draining_uvicorn_server_config_and_handle_exit_call_soon_threadsafe(self) -> None:
        settings = OpsSettings(
            app_env="local",
            lame_duck_timeout_sec=5,
            sse_drain_timeout_sec=55,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        app = create_app(settings=settings, open_db_pool=False, open_redis=False)
        server = create_server(fastapi_app=app, settings=settings)
        assert isinstance(server, DrainingUvicornServer)
        assert server.config.timeout_lame_duck == 5
        assert server.config.timeout_graceful_shutdown == 60

        async with app.router.lifespan_context(app):
            server._loop = asyncio.get_running_loop()
            assert app.state.runtime.is_draining is False
            assert app.state.runtime.drain_event.is_set() is False

            server.handle_exit(signal.SIGTERM, None)
            assert app.state.runtime.is_draining is True
            assert server.should_exit is True
            await asyncio.wait_for(app.state.runtime.drain_event.wait(), timeout=1.0)
            assert app.state.runtime.drain_event.is_set() is True

    async def test_lifespan_partial_startup_failure_closes_already_opened_pool(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        closed: list[str] = []

        class FakeEngine:
            def __init__(self, name: str) -> None:
                self.name = name

            async def dispose(self) -> None:
                closed.append(self.name)

        class FakePool:
            def __init__(self, name: str, *, fail_open: bool = False) -> None:
                self.name = name
                self.fail_open = fail_open

            async def open(self, *, wait: bool = True) -> None:
                del wait
                if self.fail_open:
                    raise RuntimeError("langgraph pool failed to open")

            async def close(self) -> None:
                closed.append(self.name)

        async def _fake_probe(_engine: Any, *, timeout_sec: float = 5.0) -> None:
            del timeout_sec
            return None

        monkeypatch.setattr(
            ops_runtime_module,
            "create_async_pg_engine",
            lambda _dsn, **_kw: FakeEngine("ops_engine"),
        )
        monkeypatch.setattr(ops_runtime_module, "create_session_factory", lambda _eng: object())
        monkeypatch.setattr(ops_runtime_module, "probe_engine_startup", _fake_probe)
        monkeypatch.setattr(
            ops_runtime_module,
            "create_langgraph_pool",
            lambda _dsn, **_kw: FakePool("langgraph_pool", fail_open=True),
        )

        settings = OpsSettings(
            app_env="local",
            lame_duck_timeout_sec=7,
            sse_drain_timeout_sec=33,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        app = create_app(settings=settings, open_db_pool=True, open_redis=False)
        server = create_server(fastapi_app=app)
        assert server.config.timeout_lame_duck == 7
        assert server.config.timeout_graceful_shutdown == 38

        with pytest.raises(RuntimeError, match="langgraph pool failed to open"):
            async with app.router.lifespan_context(app):
                pass
        assert "ops_engine" in closed
        assert "langgraph_pool" in closed

    async def test_ops_runtime_early_sigterm_preserves_drain_and_partial_startup_probe_failure_rolls_back(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 1. Early SIGTERM delivered BEFORE lifespan startup() must not lose draining state or drain_event
        early_settings = OpsSettings(
            app_env="local",
            sse_drain_timeout_sec=0,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        early_runtime = OpsRuntime(settings=early_settings)
        early_runtime.begin_drain(None)
        assert early_runtime.is_draining is True

        await early_runtime.startup(open_db_pool=False, open_redis=False)
        try:
            assert early_runtime.is_draining is True
            assert early_runtime.drain_event.is_set() is True
            await asyncio.wait_for(early_runtime.sse_cancel_event.wait(), timeout=1.0)
            assert early_runtime.sse_cancel_event.is_set() is True
        finally:
            await early_runtime.aclose()

        # 2. Partial startup() failure during probe_engine_startup() must still dispose ops_engine on aclose()
        disposed: list[str] = []

        class _FakeEngine:
            async def dispose(self) -> None:
                disposed.append("ops_engine")

        async def _failing_probe(_engine: Any, *, timeout_sec: float = 5.0) -> None:
            del timeout_sec
            raise RuntimeError("startup DB probe timeout")

        monkeypatch.setattr(
            ops_runtime_module,
            "create_async_pg_engine",
            lambda _dsn, **_kw: _FakeEngine(),
        )
        monkeypatch.setattr(ops_runtime_module, "create_session_factory", lambda _eng: object())
        monkeypatch.setattr(ops_runtime_module, "probe_engine_startup", _failing_probe)

        failing_runtime = OpsRuntime(settings=early_settings)
        with pytest.raises(RuntimeError, match="startup DB probe timeout"):
            await failing_runtime.startup(open_db_pool=True, open_redis=False)
        await failing_runtime.aclose()
        assert disposed == ["ops_engine"]
        assert failing_runtime.ops_engine is None

    async def test_ops_and_retrieval_runtime_aclose_clear_all_handles_and_are_idempotent(self) -> None:
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        runtime = OpsRuntime(settings=settings)
        await runtime.startup(open_db_pool=False, open_redis=False)
        assert runtime.observability is not None
        assert runtime.model_router is not None
        assert runtime.retrieval_client is not None
        assert runtime.mcp_client is not None

        close_counts = {"obs": 0, "router": 0, "retrieval": 0, "mcp": 0}

        obs_obj = runtime.observability
        obs_obj._enabled = True

        def _count_obs_shutdown() -> None:
            close_counts["obs"] += 1

        async def _count_router_close() -> None:
            close_counts["router"] += 1

        async def _count_retrieval_close() -> None:
            close_counts["retrieval"] += 1

        async def _count_mcp_close() -> None:
            close_counts["mcp"] += 1

        obs_obj.shutdown = _count_obs_shutdown  # type: ignore[method-assign]
        runtime.model_router.aclose = _count_router_close  # type: ignore[method-assign]
        runtime.retrieval_client.aclose = _count_retrieval_close  # type: ignore[method-assign]
        runtime.mcp_client.aclose = _count_mcp_close  # type: ignore[method-assign]

        await runtime.aclose()
        assert runtime.observability is None
        assert runtime.model_router is None
        assert runtime.retrieval_client is None
        assert runtime.mcp_client is None
        assert runtime._owns_router is False
        assert runtime._owns_retrieval is False
        assert runtime._owns_mcp is False
        assert runtime._owns_lock is False
        assert runtime._owns_store is False
        with pytest.raises(ApiError) as exc_info:
            runtime.require_observability()
        assert exc_info.value.status_code == 503

        # Second aclose() must be an idempotent no-op (no double-shutdown / double-aclose)
        await runtime.aclose()
        assert close_counts == {"obs": 1, "router": 1, "retrieval": 1, "mcp": 1}

        # RetrievalRuntime.aclose() also clears embeddings/reranker and resets ownership flags
        ret_runtime = RetrievalRuntime(
            settings=RetrievalSettings(
                app_env="local",
                internal_api_token="tok",
                litellm_ml_base_url="http://mock-litellm:4000",
                litellm_master_key="sk-test",
            )
        )
        await ret_runtime.startup(open_db_pool=False)
        assert ret_runtime.embeddings is not None
        assert ret_runtime.reranker is not None
        assert ret_runtime.owns_embeddings is True
        assert ret_runtime.owns_reranker is True
        await ret_runtime.aclose()
        assert ret_runtime.embeddings is None
        assert ret_runtime.reranker is None
        assert ret_runtime.owns_embeddings is False
        assert ret_runtime.owns_reranker is False
        await ret_runtime.aclose()
