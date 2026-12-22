from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

from app.knowledge.api.retriever import PostgresHybridRetriever
from app.ops.config import OpsSettings
from app.ops.locks import LockLease, RedisThreadLock, ThreadLockUnavailableError, run_lock_heartbeat
from app.ops.metrics import (
    HTTP_REQUEST_DURATION_BUCKETS,
    SSE_STREAM_DURATION_BUCKETS,
    SSE_TTFT_BUCKETS,
    MetricsRegistry,
)
from app.ops.server import create_server
from app.shared.broker.protocol import QUEUE_UPSERT, RetryableConsumerError
from app.shared.broker.rabbitmq import RabbitMQEventConsumer
from app.shared.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.logging import (
    REDACTED_VALUE,
    build_log_formatter,
    configure_logging,
    mask_dsn_credentials,
    thread_id_var,
    trace_id_var,
)
from app.shared.middleware import DEFAULT_CSP_POLICY, SecurityHeadersMiddleware, TraceIdMiddleware, resolve_trace_id
from app.shared.ml_client import MLServiceUnavailableError

_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")


class TestStructlogLoggingContract:
    def test_json_format_preserves_event_message_and_masks_secrets_and_dsns(self) -> None:
        formatter = build_log_formatter("api", log_format="json", app_env="local")
        trace_tok = trace_id_var.set("a" * 32)
        thread_tok = thread_id_var.set("thread-42")
        try:
            record = logging.LogRecord(
                name="app.ops.test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="Connecting to %s with lock %s",
                args=("postgresql://ops_api_rw:super_secret_pw@postgres:5432/ops_flow", "lk-123"),
                exc_info=None,
            )
            record.event = "db_connect_attempt"
            record.latency_ms = 12
            record.authorization = "Bearer top-secret"
            record.X_ADMIN_KEY = "dev-admin-key"
            record.__dict__["X-Admin-Key"] = "dev-admin-key"
            record.password = "pw123"
            record.passwd = "pw456"
            record.secret = "shh"
            record.internal_api_token = "tok-internal"
            record.gemini_api_key = "AIza-secret"
            record.litellm_master_key = "sk-master"
            record.lock_token = "lock-uuid-keep-visible"
            record.token_count = 128
            record.input_tokens = 100
            record.output_tokens = 28
            record.nested = {
                "Authorization": "Bearer nested-secret",
                "api_key": "nested-bare-api-key",
                "token": "nested-bare-token",
                "secret_key": "nested-secret-key",
                "master_key": "nested-master-key",
                "X-Api-Key": "nested-header-api-key",
                "X-Internal-Token": "nested-header-token",
                "dsn": "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow",
                "output_tokens": 55,
            }
            record.raw_exc = RuntimeError("postgresql://ops_api_rw:raw_exc_pw@postgres:5432/ops_flow")
            record.dsn_set = {"redis://default:set_pw@redis:6379/0"}

            line = formatter.format(record)
            parsed = json.loads(line)

            assert parsed["service"] == "api"
            assert parsed["level"] == "INFO"
            assert parsed["logger"] == "app.ops.test"
            assert parsed["trace_id"] == "a" * 32
            assert parsed["thread_id"] == "thread-42"
            assert parsed["event"] == "db_connect_attempt"
            assert parsed["message"] == "Connecting to postgresql://[REDACTED]@postgres:5432/ops_flow with lock lk-123"
            assert parsed["latency_ms"] == 12

            # Sensitive keys redacted
            assert parsed["authorization"] == REDACTED_VALUE
            assert parsed["X-Admin-Key"] == REDACTED_VALUE
            assert parsed["password"] == REDACTED_VALUE
            assert parsed["passwd"] == REDACTED_VALUE
            assert parsed["secret"] == REDACTED_VALUE
            assert parsed["internal_api_token"] == REDACTED_VALUE
            assert parsed["gemini_api_key"] == REDACTED_VALUE
            assert parsed["litellm_master_key"] == REDACTED_VALUE
            assert parsed["nested"]["Authorization"] == REDACTED_VALUE
            assert parsed["nested"]["api_key"] == REDACTED_VALUE
            assert parsed["nested"]["token"] == REDACTED_VALUE
            assert parsed["nested"]["secret_key"] == REDACTED_VALUE
            assert parsed["nested"]["master_key"] == REDACTED_VALUE
            assert parsed["nested"]["X-Api-Key"] == REDACTED_VALUE
            assert parsed["nested"]["X-Internal-Token"] == REDACTED_VALUE
            assert parsed["nested"]["dsn"] == "amqp://[REDACTED]@rabbitmq:5672/ops_flow"
            assert "raw_exc_pw" not in line
            assert "postgresql://[REDACTED]@postgres:5432/ops_flow" in parsed["raw_exc"]
            assert "set_pw" not in line
            assert parsed["dsn_set"] == ["redis://[REDACTED]@redis:6379/0"]

            # Non-sensitive allowlisted token keys preserved
            assert parsed["lock_token"] == "lock-uuid-keep-visible"
            assert parsed["token_count"] == 128
            assert parsed["input_tokens"] == 100
            assert parsed["output_tokens"] == 28
            assert parsed["nested"]["output_tokens"] == 55
        finally:
            trace_id_var.reset(trace_tok)
            thread_id_var.reset(thread_tok)

    def test_exception_dsn_is_redacted_and_default_event_matches_message(self) -> None:
        formatter = build_log_formatter("outbox-relay", log_format="json", app_env="production")
        try:
            raise RuntimeError("Failed to connect: postgresql://postgres:verysecret@db:5432/ops_flow")
        except RuntimeError:
            import sys

            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="app.relay.worker",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="DB failure for %s",
            args=("redis://default:rpass@redis:6379/0",),
            exc_info=exc_info,
        )
        parsed = json.loads(formatter.format(record))
        assert parsed["event"] == "DB failure for redis://[REDACTED]@redis:6379/0"
        assert parsed["message"] == parsed["event"]
        assert "verysecret" not in parsed["exception"]
        assert "postgresql://[REDACTED]@db:5432/ops_flow" in parsed["exception"]

    def test_production_enforces_json_even_when_console_requested(self) -> None:
        prod_fmt = build_log_formatter("api", log_format="console", app_env="production")
        record = logging.LogRecord(
            name="app.ops.main",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="booted",
            args=(),
            exc_info=None,
        )
        parsed = json.loads(prod_fmt.format(record))
        assert parsed["event"] == "booted"
        assert parsed["message"] == "booted"

        local_console_fmt = build_log_formatter("api", log_format="console", app_env="local")
        rendered = local_console_fmt.format(record)
        with pytest.raises(json.JSONDecodeError):
            json.loads(rendered)

    def test_mask_dsn_credentials_redacts_password_only_redis_and_rediss_urls(self) -> None:
        assert mask_dsn_credentials("redis://:secret@redis:6379/0") == "redis://[REDACTED]@redis:6379/0"
        assert mask_dsn_credentials("rediss://:secret@redis.prod:6379/0") == "rediss://[REDACTED]@redis.prod:6379/0"
        assert mask_dsn_credentials("postgresql://user:pw@db:5432/ops") == "postgresql://[REDACTED]@db:5432/ops"
        assert mask_dsn_credentials("redis://redis:6379/0") == "redis://redis:6379/0"

    def test_configure_logging_propagates_uvicorn_access_as_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        buf = io.StringIO()
        monkeypatch.setattr("sys.stdout", buf)

        uv_access = logging.getLogger("uvicorn.access")
        uv_access.addHandler(logging.NullHandler())
        uv_access.propagate = False

        configure_logging("api", "INFO", log_format="json", app_env="local")
        assert uv_access.handlers == []
        assert uv_access.propagate is True

        uv_access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:50000", "GET", "/health", "1.1", 200)
        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed["logger"] == "uvicorn.access"
        assert parsed["service"] == "api"
        assert 'GET /health HTTP/1.1" 200' in parsed["message"]

    def test_draining_uvicorn_server_disables_default_log_config(self) -> None:
        dummy_app = FastAPI()
        server = create_server(fastapi_app=dummy_app, settings=OpsSettings())
        assert server.config.log_config is None


class TestSharedMiddlewareAndMetrics:
    def test_resolve_trace_id_normalizes_to_w3c_32hex(self) -> None:
        upper = "ABCDEF0123456789ABCDEF0123456789"
        assert resolve_trace_id(upper) == upper.lower()

        for raw in (None, "", "   ", "not-a-hex-trace", "abc123", "g" * 32):
            resolved = resolve_trace_id(raw)
            assert _HEX_32_RE.fullmatch(resolved) is not None
            assert resolved != (raw or "").strip()

    async def test_trace_id_middleware_normalizes_header_and_invokes_callback(self) -> None:
        recorded: list[tuple[str, int, float, str]] = []

        def on_complete(scope: Any, status_code: int, duration_sec: float, content_type: str) -> None:
            recorded.append((str(scope.get("path")), status_code, duration_sec, content_type))

        app = FastAPI()
        app.add_middleware(TraceIdMiddleware, on_request_complete=on_complete)

        @app.get("/ping")
        async def ping() -> JSONResponse:
            return JSONResponse({"trace_id": trace_id_var.get()})

        @app.get("/stream")
        async def stream() -> StreamingResponse:
            async def _gen():
                yield "data: ok\n\n"

            return StreamingResponse(_gen(), media_type="text/event-stream")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get("/ping", headers={"X-Trace-Id": "custom-non-hex"})
            assert r1.status_code == 200
            tid1 = r1.headers["x-trace-id"]
            assert _HEX_32_RE.fullmatch(tid1)
            assert r1.json()["trace_id"] == tid1

            valid_hex = "0123456789abcdef0123456789abcdef"
            r2 = await client.get("/stream", headers={"X-Trace-Id": valid_hex.upper()})
            assert r2.status_code == 200
            assert r2.headers["x-trace-id"] == valid_hex

        assert len(recorded) == 2
        assert recorded[0][0] == "/ping"
        assert recorded[0][1] == 200
        assert recorded[0][2] >= 0.0
        assert "application/json" in recorded[0][3]

        assert recorded[1][0] == "/stream"
        assert recorded[1][1] == 200
        assert "text/event-stream" in recorded[1][3]

    def test_metrics_registry_declares_three_histograms_with_custom_buckets(self) -> None:
        reg = MetricsRegistry()
        reg.http_request_duration_seconds.labels(method="GET", path="/health").observe(0.02)
        reg.sse_stream_duration_seconds.labels(path="/api/v1/chat/stream").observe(12.5)
        reg.sse_ttft_seconds.labels(path="/api/v1/chat/stream").observe(1.4)

        body, _ = reg.render()
        text = body.decode("utf-8")

        assert "api_http_request_duration_seconds_bucket" in text
        assert "api_sse_stream_duration_seconds_bucket" in text
        assert "api_sse_ttft_seconds_bucket" in text

        for upper in HTTP_REQUEST_DURATION_BUCKETS:
            assert f'le="{upper}"' in text
        for upper in SSE_STREAM_DURATION_BUCKETS:
            assert f'le="{upper}"' in text
        for upper in SSE_TTFT_BUCKETS:
            assert f'le="{upper}"' in text

    async def test_security_headers_middleware_enforces_headers_and_exempts_docs_from_csp(self) -> None:
        app = FastAPI()
        app.add_middleware(SecurityHeadersMiddleware)

        @app.get("/health")
        async def health() -> JSONResponse:
            return JSONResponse({"status": "ok"})

        @app.get("/docs")
        async def docs() -> JSONResponse:
            return JSONResponse({"docs": True})

        @app.get("/docs/oauth2-redirect")
        async def docs_oauth() -> JSONResponse:
            return JSONResponse({"oauth": True})

        @app.get("/redoc")
        async def redoc() -> JSONResponse:
            return JSONResponse({"redoc": True})

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            res_health = await client.get("/health")
            assert res_health.headers["x-content-type-options"] == "nosniff"
            assert res_health.headers["x-frame-options"] == "DENY"
            assert res_health.headers["referrer-policy"] == "no-referrer"
            assert res_health.headers["content-security-policy"] == DEFAULT_CSP_POLICY

            for exempt_path in ("/docs", "/docs/", "/docs/oauth2-redirect", "/redoc", "/redoc/"):
                res_exempt = await client.get(exempt_path)
                assert res_exempt.headers["x-content-type-options"] == "nosniff"
                assert res_exempt.headers["x-frame-options"] == "DENY"
                assert res_exempt.headers["referrer-policy"] == "no-referrer"
                assert "content-security-policy" not in res_exempt.headers

        app_no_csp = FastAPI()
        app_no_csp.add_middleware(SecurityHeadersMiddleware, csp_policy=None)

        @app_no_csp.get("/ping")
        async def ping() -> JSONResponse:
            return JSONResponse({"ok": True})

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_no_csp), base_url="http://test") as client:
            res_no_csp = await client.get("/ping")
            assert res_no_csp.headers["x-content-type-options"] == "nosniff"
            assert res_no_csp.headers["x-frame-options"] == "DENY"
            assert res_no_csp.headers["referrer-policy"] == "no-referrer"
            assert "content-security-policy" not in res_no_csp.headers


class TestWave1ReliabilityHotfixes:
    async def test_rabbitmq_delays_0_5s_before_nack_when_transfer_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        events: list[str] = []

        async def fake_sleep(delay: float) -> None:
            events.append(f"sleep:{delay}")

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        captured_callback: list[Any] = []

        class _FakeQueue:
            async def consume(self, callback: Any, **_kwargs: Any) -> str:
                captured_callback.append(callback)
                return "tag-1"

            async def cancel(self, _tag: str) -> None:
                return None

        class _FakeChannel:
            is_closed = False

            async def set_qos(self, **_kwargs: Any) -> None:
                return None

            async def close(self) -> None:
                return None

        class _FakeConnection:
            is_closed = False

            async def channel(self, **_kwargs: Any) -> _FakeChannel:
                return _FakeChannel()

            async def close(self) -> None:
                return None

        consumer = RabbitMQEventConsumer("amqp://guest:guest@localhost:5672/")
        consumer._connection = _FakeConnection()

        async def fake_declare(_ch: Any) -> dict[str, Any]:
            return {QUEUE_UPSERT: _FakeQueue()}

        captured_error_codes: list[str | None] = []

        async def fail_transfer(**kwargs: Any) -> None:
            events.append("transfer_failed")
            captured_error_codes.append(kwargs.get("error_code"))
            raise RuntimeError("broker publish confirm failed")

        monkeypatch.setattr("app.shared.broker.rabbitmq.declare_knowledge_topology", fake_declare)
        monkeypatch.setattr(consumer, "_transfer_then_ack", fail_transfer)

        async def failing_handler(_evt: KnowledgeSyncEvent, _ctx: Any) -> None:
            raise RetryableConsumerError("transient_err", "transient")

        await consumer.start(QUEUE_UPSERT, failing_handler, prefetch_count=1)

        event = KnowledgeSyncEvent(
            source_type="BOARD_POST",
            source_key="1",
            source_record_id=1,
            source_version=1,
            op_type="UPSERT",
            op_rank=0,
            content_hash="b" * 64,
            trace_id="a" * 32,
            payload=EventPayload(title="T", body="hello", metadata=EventMetadata(category="OPS")),
        )

        class _FakeIncoming:
            def __init__(self) -> None:
                self.headers = {"x-trace-id": "a" * 32, "x-retry-count": 0, "x-source-queue": QUEUE_UPSERT}
                self.body = event.model_dump_json().encode("utf-8")
                self.message_id = str(event.event_id)

            async def ack(self) -> None:
                events.append("ack")

            async def nack(self, *, requeue: bool = False) -> None:
                events.append(f"nack:{requeue}")

        await captured_callback[0](_FakeIncoming())
        assert events == ["transfer_failed", "sleep:0.5", "nack:True"]
        assert captured_error_codes == ["transient_err"]

    async def test_redis_thread_lock_uses_register_script_and_bounded_retry_delay(self) -> None:
        script_calls: list[tuple[str, list[str], list[str]]] = []

        class _FakeScript:
            def __init__(self, lua: str) -> None:
                self._lua = lua

            async def __call__(self, *, keys: list[str], args: list[str]) -> int:
                script_calls.append((self._lua.strip().splitlines()[0], keys, args))
                return 1

        class _FakeRedisWithScripts:
            def register_script(self, lua: str) -> _FakeScript:
                return _FakeScript(lua)

            async def eval(self, *_args: Any, **_kwargs: Any) -> int:
                raise AssertionError("eval() should not be called when register_script is supported")

            async def exists(self, _key: str) -> int:
                return 1

        lock = RedisThreadLock(client=_FakeRedisWithScripts(), ttl_ms=30_000)
        lease = await lock.try_acquire("t-evalsha")
        assert lease is not None
        assert await lock.renew(lease) is True
        assert await lock.release(lease) is True
        assert len(script_calls) == 3

        # Verify retry delay caps at min(interval_sec, 2.0, remaining_before_fence) after 1st transient failure.
        observed_timeouts: list[float] = []
        original_wait_for = asyncio.wait_for

        async def spy_wait_for(aw: Any, *args: Any, **kwargs: Any) -> Any:
            wait_limit = kwargs.get("timeout", args[0] if args else None)
            if wait_limit is not None:
                observed_timeouts.append(wait_limit)
            # Short-circuit wait on stop_event.wait() to simulate timer elapsed immediately.
            if hasattr(aw, "cr_code") and aw.cr_code.co_name == "wait":
                aw.close()
                raise TimeoutError
            return await original_wait_for(aw, *args, **kwargs)

        class _FlakyLock:
            def __init__(self) -> None:
                self.calls = 0

            async def renew(self, _lease: LockLease) -> bool:
                self.calls += 1
                if self.calls == 1:
                    raise ThreadLockUnavailableError("transient redis hiccup")
                return True

        stop_event = asyncio.Event()
        lock_lost_event = asyncio.Event()
        flaky = _FlakyLock()
        now = asyncio.get_running_loop().time()

        # Run a controlled 2-iteration heartbeat with long interval_sec=10.0.
        import time

        lease_long = LockLease(
            thread_id="t-retry",
            owner_token="tok",
            ttl_ms=30_000,
            acquired_monotonic=time.monotonic(),
            lease_deadline=time.monotonic() + 30.0,
        )

        class _StopAfterSecondRenew:
            def __init__(self) -> None:
                self.calls = 0

            async def renew(self, _lease: LockLease) -> bool:
                self.calls += 1
                if self.calls == 1:
                    raise ThreadLockUnavailableError("transient")
                stop_event.set()
                return True

        monkeypatch_wait = spy_wait_for
        orig = asyncio.wait_for
        asyncio.wait_for = monkeypatch_wait  # type: ignore[assignment]
        try:
            await run_lock_heartbeat(
                _StopAfterSecondRenew(),  # type: ignore[arg-type]
                lease_long,
                lock_lost_event=lock_lost_event,
                stop_event=stop_event,
                interval_sec=10.0,
                safety_margin_sec=5.0,
            )
        finally:
            asyncio.wait_for = orig

        _ = (now, flaky)
        assert not lock_lost_event.is_set()
        # 1st sleep uses interval_sec (10.0); 2nd sleep after 1st failure is capped at 2.0s!
        assert observed_timeouts[0] == pytest.approx(10.0, abs=0.5)
        assert observed_timeouts[2] == pytest.approx(2.0, abs=0.05)

    async def test_retriever_enforces_statement_timeout_deadline_and_rerank_budget_guard(self) -> None:
        executed_sql: list[str] = []
        tx_entries = 0

        class _FakeCursor:
            async def __aenter__(self) -> _FakeCursor:
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

            async def execute(self, sql: str, _params: Any = None) -> None:
                executed_sql.append(sql.strip())

            async def fetchall(self) -> list[dict[str, Any]]:
                return [
                    {
                        "id": 1,
                        "source_type": "POLICY_DOC",
                        "source_key": "POL-1",
                        "source_record_id": 1,
                        "source_version": 1,
                        "chunk_index": 0,
                        "section_title": "Sec",
                        "content": "경비 한도 규정",
                        "metadata": {"doc_code": "POL-1", "title": "경비 규정"},
                        "cosine_sim": 0.9,
                        "rrf_score": 0.05,
                        "dense_rank": 1,
                        "fts_rank": 1,
                        "bigm_rank": 1,
                    }
                ]

        class _FakeConn:
            @asynccontextmanager
            async def transaction(self):
                nonlocal tx_entries
                tx_entries += 1
                yield

            def cursor(self, **_kwargs: Any) -> _FakeCursor:
                return _FakeCursor()

        class _FakePool:
            @asynccontextmanager
            async def connection(self):
                yield _FakeConn()

        class _FastEmbeddings:
            async def aembed_query(self, _q: str) -> list[float]:
                return [0.1] * 4

        class _SlowEmbeddings:
            async def aembed_query(self, _q: str) -> list[float]:
                await asyncio.sleep(0.2)
                return [0.1] * 4

        rerank_called = False

        class _SpyReranker:
            async def ascore(self, _q: str, docs: list[str]) -> list[float]:
                nonlocal rerank_called
                rerank_called = True
                return [0.9 for _ in docs]

        # 1. Verify all 3 modes run inside a transaction and issue SET LOCAL statement_timeout = '3000ms'
        retriever = PostgresHybridRetriever(
            pool=_FakePool(),  # type: ignore[arg-type]
            embeddings=_FastEmbeddings(),  # type: ignore[arg-type]
            reranker=_SpyReranker(),  # type: ignore[arg-type]
        )
        for mode in ("vector", "lexical", "hybrid_rerank"):
            executed_sql.clear()
            res = await retriever.search("경비 규정", top_k=3, mode=mode)
            assert res.signal == "OK"
            assert "SET LOCAL statement_timeout = '3000ms'" in executed_sql
        assert tx_entries == 3

        # 2. End-to-end deadline timeout converts to MLServiceUnavailableError
        slow_retriever = PostgresHybridRetriever(
            pool=_FakePool(),  # type: ignore[arg-type]
            embeddings=_SlowEmbeddings(),  # type: ignore[arg-type]
            reranker=_SpyReranker(),  # type: ignore[arg-type]
            search_timeout_sec=0.05,
        )
        with pytest.raises(MLServiceUnavailableError, match="end-to-end deadline"):
            await slow_retriever.search("경비 규정", top_k=3, mode="hybrid_rerank")

        # 3. Remaining budget < rerank_min_remaining_sec fails closed BEFORE calling reranker.ascore
        rerank_called = False
        tight_budget_retriever = PostgresHybridRetriever(
            pool=_FakePool(),  # type: ignore[arg-type]
            embeddings=_FastEmbeddings(),  # type: ignore[arg-type]
            reranker=_SpyReranker(),  # type: ignore[arg-type]
            search_timeout_sec=0.5,
            rerank_min_remaining_sec=1.0,
        )
        with pytest.raises(MLServiceUnavailableError, match="Insufficient retrieval budget"):
            await tight_budget_retriever.search("경비 규정", top_k=3, mode="hybrid_rerank")
        assert rerank_called is False


class TestWave3MetricsSeparationAndMcpLogParity:
    async def test_api_rest_sse_ttft_histograms_are_mutually_isolated_and_exclude_metrics(self) -> None:
        from langchain_core.messages import AIMessageChunk

        from app.ops.llm import ModelRouter
        from app.ops.main import create_app
        from tests.conftest import FakeStreamingChatModel

        fast_ok = FakeStreamingChatModel(
            route_result="simple",
            chunks=[
                AIMessageChunk(content="안녕"),
                AIMessageChunk(content="하세요"),
            ],
        )
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fast_ok, main_model=fast_ok),
            open_db_pool=False,
            open_redis=False,
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # 1. REST request -> recorded in api_http_request_duration_seconds ONLY
                assert (await client.get("/health")).status_code == 200

                # 2. Fast JSON rejection on SSE endpoint (422) -> http_requests_total ONLY (neither histogram!)
                r_422 = await client.post("/api/v1/chat/stream", json={"message": "   "})
                assert r_422.status_code == 422

                # Scrape /metrics twice to confirm /metrics itself is excluded from self-scraping
                assert (await client.get("/metrics")).status_code == 200
                m1 = (await client.get("/metrics")).text
                assert 'path="/metrics"' not in m1
                assert 'api_http_request_duration_seconds_count{method="GET",path="/health"} 1.0' in m1
                assert 'path="/api/v1/chat/stream"' not in "\n".join(
                    line for line in m1.splitlines() if line.startswith("api_http_request_duration_seconds")
                )
                assert "api_sse_stream_duration_seconds_count" not in m1
                assert "api_sse_ttft_seconds_count" not in m1
                assert 'api_http_requests_total{method="POST",path="/api/v1/chat/stream",status="422"} 1.0' in m1

                # 3. Successful SSE stream with 2 tokens -> SSE duration count=1, TTFT count=1, REST histogram untouched
                r_sse = await client.post("/api/v1/chat/stream", json={"thread_id": "m-ok", "message": "안녕"})
                assert r_sse.status_code == 200
                m2 = (await client.get("/metrics")).text
                assert 'api_sse_stream_duration_seconds_count{path="/api/v1/chat/stream"} 1.0' in m2
                assert 'api_sse_ttft_seconds_count{path="/api/v1/chat/stream"} 1.0' in m2
                assert 'path="/api/v1/chat/stream"' not in "\n".join(
                    line for line in m2.splitlines() if line.startswith("api_http_request_duration_seconds")
                )

                # 4. Stream failing BEFORE first token -> SSE duration increments to 2, TTFT remains 1!
                fast_ok.raise_on_call = RuntimeError("fail before token")
                r_fail = await client.post("/api/v1/chat/stream", json={"thread_id": "m-err", "message": "실패"})
                assert r_fail.status_code == 200
                m3 = (await client.get("/metrics")).text
                assert 'api_sse_stream_duration_seconds_count{path="/api/v1/chat/stream"} 2.0' in m3
                assert 'api_sse_ttft_seconds_count{path="/api/v1/chat/stream"} 1.0' in m3

    def test_mcp_server_log_formatter_matches_shared_schema_and_redaction_rules(self) -> None:
        import subprocess
        from pathlib import Path

        mcp_python = Path(__file__).resolve().parents[2] / "mcp_server" / ".venv" / "bin" / "python"
        assert mcp_python.exists()
        probe_code = (
            "import json, logging, sys\n"
            "from mcp_server.log_config import McpJsonFormatter, trace_id_var\n"
            "fmt = McpJsonFormatter('mcp-server')\n"
            "tok = trace_id_var.set('b' * 32)\n"
            "try:\n"
            "    try:\n"
            "        raise RuntimeError('dsn postgresql://mcp_readonly:mcp_ro_pass@postgres:5432/ops_flow')\n"
            "    except RuntimeError:\n"
            "        exc_info = sys.exc_info()\n"
            "    rec = logging.LogRecord('mcp_server.test', logging.ERROR, 'mcp_server/server.py', 1, 'tool failed', (), exc_info)\n"
            "    rec.event = 'mcp_tool_error'\n"
            "    rec.authorization = 'Bearer sec-token'\n"
            "    rec.mcp_api_token = 'dev-mcp-secret'\n"
            "    rec.nested = {'api_key': 'bare-ak', 'X-Internal-Token': 'hdr-tok', 'redis_url': 'redis://:redis_only_pw@redis:6379/0', 'rediss_url': 'rediss://:tls_pw@redis:6379/0', 'raw_exc': ValueError('postgresql://u:exc_pw@db/ops')}\n"
            "    rec.lock_token = 'keep-lock-token'\n"
            "    rec.output_tokens = 42\n"
            "    print(fmt.format(rec))\n"
            "finally:\n"
            "    trace_id_var.reset(tok)\n"
        )
        proc = subprocess.run(
            [str(mcp_python), "-c", probe_code],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(proc.stdout.strip())
        for required_key in ("timestamp", "level", "service", "logger", "trace_id", "thread_id", "event", "message"):
            assert required_key in parsed
        assert parsed["service"] == "mcp-server"
        assert parsed["trace_id"] == "b" * 32
        assert parsed["event"] == "mcp_tool_error"
        assert parsed["authorization"] == REDACTED_VALUE
        assert parsed["mcp_api_token"] == REDACTED_VALUE
        assert parsed["nested"]["api_key"] == REDACTED_VALUE
        assert parsed["nested"]["X-Internal-Token"] == REDACTED_VALUE
        assert parsed["nested"]["redis_url"] == "redis://[REDACTED]@redis:6379/0"
        assert parsed["nested"]["rediss_url"] == "rediss://[REDACTED]@redis:6379/0"
        assert "redis_only_pw" not in proc.stdout
        assert "tls_pw" not in proc.stdout
        assert "exc_pw" not in proc.stdout
        assert "postgresql://[REDACTED]@db/ops" in parsed["nested"]["raw_exc"]
        assert parsed["lock_token"] == "keep-lock-token"
        assert parsed["output_tokens"] == 42
        assert "mcp_ro_pass" not in parsed["exception"]
        assert "postgresql://[REDACTED]@postgres:5432/ops_flow" in parsed["exception"]

    def test_mcp_server_logging_and_db_helpers_match_shared_parity(self) -> None:
        from app.shared import logging as shared_logging
        from app.shared import sqlalchemy as shared_sqlalchemy
        from mcp_server import database as mcp_database
        from mcp_server import log_config as mcp_log_config

        # Logging parity: sensitive key sets, allowlisted keys, and DSN redaction regex
        assert mcp_log_config.REDACTED_VALUE == shared_logging.REDACTED_VALUE
        assert mcp_log_config._DSN_CREDENTIAL_RE.pattern == shared_logging._DSN_CREDENTIAL_RE.pattern
        assert mcp_log_config._SENSITIVE_EXACT_KEYS == shared_logging._SENSITIVE_EXACT_KEYS
        assert mcp_log_config._SENSITIVE_SUFFIXES == shared_logging._SENSITIVE_SUFFIXES
        assert mcp_log_config._NON_SENSITIVE_EXACT_KEYS == shared_logging._NON_SENSITIVE_EXACT_KEYS
        assert mcp_log_config._NON_SENSITIVE_SUFFIXES == shared_logging._NON_SENSITIVE_SUFFIXES

        for sample in (
            "redis://:secret@redis:6379/0",
            "rediss://:secret@redis.prod:6379/0",
            "postgresql://user:pass@postgres:5432/ops_flow",
        ):
            assert mcp_log_config._redact_sensitive_value(sample) == shared_logging.mask_dsn_credentials(sample)

        # DB parity: pool/connect constants, DSN normalization, and PgBouncer connect_args
        assert mcp_database.DEFAULT_POOL_TIMEOUT_SEC == shared_sqlalchemy.DEFAULT_POOL_TIMEOUT_SEC
        assert mcp_database.DEFAULT_POOL_RECYCLE_SEC == shared_sqlalchemy.DEFAULT_POOL_RECYCLE_SEC
        assert mcp_database.DEFAULT_QUERY_CACHE_SIZE == shared_sqlalchemy.DEFAULT_QUERY_CACHE_SIZE
        assert mcp_database.DEFAULT_CONNECT_TIMEOUT_SEC == shared_sqlalchemy.DEFAULT_CONNECT_TIMEOUT_SEC

        for raw_dsn in (
            "postgres://u:p@db:5432/ops_flow",
            "postgresql://u:p@db:5432/ops_flow",
            "postgresql+psycopg://u:p@db:5432/ops_flow",
        ):
            assert mcp_database.to_sqlalchemy_psycopg_dsn(raw_dsn) == shared_sqlalchemy.to_sqlalchemy_psycopg_dsn(
                raw_dsn
            )

        shared_engine = shared_sqlalchemy.create_async_pg_engine(
            "postgresql://u:p@db:5432/ops_flow",
            pool_size=2,
            max_overflow=2,
        )
        mcp_engine = mcp_database.create_mcp_engine(
            "postgresql://u:p@db:5432/ops_flow",
            pool_size=2,
            max_overflow=2,
        )
        try:
            assert shared_engine.pool._pre_ping is True
            assert mcp_engine.pool._pre_ping is True
            assert shared_engine.pool._recycle == shared_sqlalchemy.DEFAULT_POOL_RECYCLE_SEC
            assert mcp_engine.pool._recycle == mcp_database.DEFAULT_POOL_RECYCLE_SEC

            # Verify connect_args prepare_threshold=None and connect_timeout parity
            from unittest.mock import patch

            with patch.object(shared_sqlalchemy, "create_async_engine") as spy_shared:
                shared_sqlalchemy.create_async_pg_engine("postgresql://u:p@db:5432/ops", pool_size=2, max_overflow=2)
            with patch.object(mcp_database, "create_async_engine") as spy_mcp:
                mcp_database.create_mcp_engine("postgresql://u:p@db:5432/ops", pool_size=2, max_overflow=2)

            shared_kwargs = spy_shared.call_args.kwargs
            mcp_kwargs = spy_mcp.call_args.kwargs
            assert shared_kwargs["connect_args"] == mcp_kwargs["connect_args"]
            assert shared_kwargs["connect_args"]["prepare_threshold"] is None
            assert shared_kwargs["connect_args"]["connect_timeout"] == 5
            assert shared_kwargs["pool_pre_ping"] is True and mcp_kwargs["pool_pre_ping"] is True
            assert shared_kwargs["pool_use_lifo"] is True and mcp_kwargs["pool_use_lifo"] is True
            assert shared_kwargs["pool_recycle"] == mcp_kwargs["pool_recycle"] == 1800
            assert shared_kwargs["query_cache_size"] == mcp_kwargs["query_cache_size"] == 200
        finally:
            shared_engine.sync_engine.dispose()
            mcp_engine.sync_engine.dispose()

    def test_mcp_server_bind_request_trace_id_validates_32hex(self) -> None:
        import subprocess
        from pathlib import Path

        mcp_python = Path(__file__).resolve().parents[2] / "mcp_server" / ".venv" / "bin" / "python"
        assert mcp_python.exists()
        probe_code = (
            "from mcp_server import server\n"
            "from mcp_server.log_config import trace_id_var\n"
            "cases = [\n"
            "    ('ABCDEF0123456789ABCDEF0123456789', 'abcdef0123456789abcdef0123456789'),\n"
            "    ('  0123456789abcdef0123456789abcdef  ', '0123456789abcdef0123456789abcdef'),\n"
            "    ('not-a-hex-trace', None),\n"
            "    ('abc123', None),\n"
            "    ('g' * 32, None),\n"
            "    ('', None),\n"
            "]\n"
            "for raw, expected in cases:\n"
            "    server.get_http_headers = lambda r=raw: {'x-trace-id': r}\n"
            "    tid, tok = server._bind_request_trace_id()\n"
            "    try:\n"
            "        assert tid == expected, (raw, tid, expected)\n"
            "        assert trace_id_var.get() == expected\n"
            "    finally:\n"
            "        trace_id_var.reset(tok)\n"
        )
        proc = subprocess.run(
            [str(mcp_python), "-c", probe_code],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
