from __future__ import annotations

import asyncio
import signal
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessageChunk

from app.knowledge.api.core.runtime import RetrievalRuntime
from app.knowledge.common.config import RetrievalSettings
from app.ops.api.core import runtime as ops_runtime_module
from app.ops.api.core.auth import get_current_user
from app.ops.api.core.runtime import OpsRuntime, run_bounded_obs_shutdown
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.main import create_app
from app.ops.api.server import DrainingUvicornServer, create_server
from app.ops.common.config import OpsSettings
from app.shared.contracts.ids import new_uuidv7
from app.shared.db.pool import check_db_health
from app.shared.http.errors import ApiError
from tests.helpers import FakeStreamingChatModel, parse_sse_events


class TestGracefulShutdownAndLifespan:
    async def test_draining_rejects_new_streams_ready_503_and_cancel_emits_server_shutdown(self) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_chat = FakeStreamingChatModel(
            chunk_delay=0.12,
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "first "}]),
                AIMessageChunk(content=[{"type": "text", "text": "second"}]),
            ],
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, chat_model=fake_chat),
            open_db_pool=False,
            open_redis=False,
        )
        test_user = CurrentUser(
            id=new_uuidv7(),
            user_key="EMP-001",
            display_name="김민수",
            actor_role=ActorRole.MEMBER,
            employee_id=new_uuidv7(),
            emp_code="EMP-001",
            employment_status=EmploymentStatus.ACTIVE,
        )
        app.dependency_overrides[get_current_user] = lambda: test_user
        shutdown_tid = str(new_uuidv7())

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

                async def trigger_cancel() -> None:
                    await asyncio.sleep(0.14)
                    app.state.runtime.sse_cancel_event.set()

                canceler = asyncio.create_task(trigger_cancel())
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": shutdown_tid, "message": "안녕"},
                )
                await canceler

                err_events = [data for name, data in parse_sse_events(resp.text) if name == "error"]
                assert len(err_events) == 1
                assert err_events[0]["code"] == "server_shutdown"
                assert err_events[0]["retryable"] is True
                assert err_events[0]["partial"] is True
                assert await app.state.runtime.thread_lock.is_locked(shutdown_tid) is False

                app.state.runtime.is_draining = True
                draining_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": str(new_uuidv7()), "message": "안녕"},
                )
                assert draining_resp.status_code == 503
                assert draining_resp.headers["retry-after"] == "5"
                assert draining_resp.json()["code"] == "server_draining"

                ready_resp = await client.get("/ready")
                assert ready_resp.status_code == 503
                assert ready_resp.json()["draining"] is True

    async def test_draining_uvicorn_server_config_and_sigterm_handle_exit(self) -> None:
        settings = OpsSettings(
            _env_file=None,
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
            server.handle_exit(signal.SIGTERM, None)
            assert app.state.runtime.is_draining is True
            assert server.should_exit is True
            await asyncio.wait_for(app.state.runtime.drain_event.wait(), timeout=1.0)

    async def test_lifespan_partial_startup_failure_rolls_back_opened_pools(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        closed: list[str] = []

        class FakeEngine:
            async def dispose(self) -> None:
                closed.append("ops_engine")

        class FakePool:
            async def open(self, *, wait: bool = True) -> None:
                del wait
                raise RuntimeError("langgraph pool failed")

            async def close(self) -> None:
                closed.append("langgraph_pool")

        async def _ok_probe(_engine: Any, *, timeout_sec: float = 5.0) -> None:
            del timeout_sec

        monkeypatch.setattr(ops_runtime_module, "create_async_pg_engine", lambda _d, **_k: FakeEngine())
        monkeypatch.setattr(ops_runtime_module, "create_session_factory", lambda _e: object())
        monkeypatch.setattr(ops_runtime_module, "probe_engine_startup", _ok_probe)
        monkeypatch.setattr(ops_runtime_module, "create_langgraph_pool", lambda _d, **_k: FakePool())

        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        app = create_app(settings=settings, open_db_pool=True, open_redis=False)
        with pytest.raises(RuntimeError, match="langgraph pool failed"):
            async with app.router.lifespan_context(app):
                pass
        assert "ops_engine" in closed
        assert "langgraph_pool" in closed

    async def test_early_sigterm_idempotent_aclose_and_bounded_obs_shutdown(self) -> None:
        early_settings = OpsSettings(
            _env_file=None,
            app_env="local",
            sse_drain_timeout_sec=0,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        runtime = OpsRuntime(settings=early_settings)
        runtime.begin_drain(None)
        await runtime.startup(open_db_pool=False, open_redis=False)
        try:
            assert runtime.is_draining is True
            await asyncio.wait_for(runtime.sse_cancel_event.wait(), timeout=1.0)
            close_counts = {"obs": 0, "router": 0}
            assert runtime.observability is not None and runtime.model_router is not None
            runtime.observability._enabled = True

            def _obs_shutdown() -> None:
                close_counts["obs"] += 1

            async def _router_close() -> None:
                close_counts["router"] += 1

            runtime.observability.shutdown = _obs_shutdown  # type: ignore[method-assign]
            runtime.model_router.aclose = _router_close  # type: ignore[method-assign]
            await runtime.aclose()
            await runtime.aclose()  # idempotent no-op
            assert close_counts == {"obs": 1, "router": 1}
            with pytest.raises(ApiError) as exc_info:
                runtime.require_observability()
            assert exc_info.value.status_code == 503
        finally:
            await runtime.aclose()

        ret_runtime = RetrievalRuntime(
            settings=RetrievalSettings(
                _env_file=None,
                app_env="local",
                internal_api_token="tok",
                litellm_ml_base_url="http://mock-litellm:4000",
                litellm_master_key="sk-test",
            )
        )
        await ret_runtime.startup(open_db_pool=False)
        await ret_runtime.aclose()
        assert ret_runtime.embeddings is None and ret_runtime.reranker is None

        # Bounded Langfuse daemon shutdown prevents hanging exit
        observed_daemon: list[bool] = []

        class _HangingObs:
            enabled = True

            def shutdown(self) -> None:
                observed_daemon.append(threading.current_thread().daemon)
                time.sleep(2.0)

        t0 = time.monotonic()
        completed = await run_bounded_obs_shutdown(_HangingObs(), timeout_sec=0.1)  # type: ignore[arg-type]
        assert completed is False
        assert (time.monotonic() - t0) < 0.5
        assert observed_daemon == [True]

    async def test_check_db_health_times_out_when_query_stalls(self) -> None:
        class _StalledCursor:
            async def __aenter__(self) -> _StalledCursor:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def execute(self, _sql: str) -> None:
                await asyncio.sleep(1.0)

            async def fetchone(self) -> tuple[int]:
                return (1,)

        class _HealthyCursor:
            def __init__(self, row: Any) -> None:
                self._row = row

            async def __aenter__(self) -> _HealthyCursor:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def execute(self, _sql: str) -> None:
                return None

            async def fetchone(self) -> Any:
                return self._row

        class _FakeConn:
            def __init__(self, cursor: Any) -> None:
                self._cursor = cursor

            def cursor(self) -> Any:
                return self._cursor

        class _FakePool:
            def __init__(self, cursor: Any) -> None:
                self._cursor = cursor

            @asynccontextmanager
            async def connection(self, **_kwargs: Any) -> Any:
                yield _FakeConn(self._cursor)

        assert await check_db_health(None, timeout_sec=0.05) is False
        assert await check_db_health(_FakePool(_HealthyCursor((1,))), timeout_sec=0.2) is True  # type: ignore[arg-type]
        assert await check_db_health(_FakePool(_HealthyCursor({"ok": 1})), timeout_sec=0.2) is True  # type: ignore[arg-type]

        started = time.monotonic()
        healthy = await check_db_health(_FakePool(_StalledCursor()), timeout_sec=0.05)  # type: ignore[arg-type]
        elapsed = time.monotonic() - started
        assert healthy is False
        assert elapsed < 0.5
