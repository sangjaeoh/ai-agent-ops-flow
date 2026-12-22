from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from typing import Any

import httpx
import psycopg
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.tools import StructuredTool
from pydantic import BaseModel
from redis import asyncio as redis_asyncio

from app.ops.agent.tools import wrap_send_team_webhook_tool
from app.ops.config import OpsSettings
from app.ops.llm import ModelRouter
from app.ops.locks import RedisThreadLock, lock_key_for_thread
from app.ops.main import create_app
from tests.conftest import FakeStreamingChatModel
from tests.helpers import ScriptedChatModel, parse_sse_events

pytestmark = pytest.mark.multi_replica


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _live_redis_lock_url() -> str:
    port = os.environ.get("REDIS_HOST_PORT", "6379").strip() or "6379"
    return f"redis://127.0.0.1:{port}/0"


def _live_ops_db_dsn() -> str:
    port = os.environ.get("POSTGRES_HOST_PORT", "5432").strip() or "5432"
    pg_user = os.environ.get("POSTGRES_USER", "postgres")
    pg_password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    pg_db = os.environ.get("POSTGRES_DB", "ops_flow")
    return f"postgresql://{pg_user}:{pg_password}@127.0.0.1:{port}/{pg_db}"


# (a) Local 2-instance deterministic tests (REDIS_TEST_URL db 2 + OPS_TEST_DB_DSN)


@pytest.mark.asyncio
async def test_local_two_instances_concurrent_stream_409_and_hitl_resume_executes_once(
    migrated_test_db: str,
    clean_redis_test_db: str,
) -> None:
    webhook_executions: list[dict[str, Any]] = []

    class _RawWebhookArgs(BaseModel):
        channel_key: str
        title: str
        message: str
        idempotency_key: str

    async def _slow_webhook(channel_key: str, title: str, message: str, idempotency_key: str) -> str:
        await asyncio.sleep(0.25)
        webhook_executions.append(
            {
                "channel_key": channel_key,
                "title": title,
                "message": message,
                "idempotency_key": idempotency_key,
            }
        )
        return json.dumps({"status": "mock_sent", "idempotency_key": idempotency_key})

    wrapped_webhook = wrap_send_team_webhook_tool(
        StructuredTool(
            name="send_team_webhook",
            description="slow webhook",
            args_schema=_RawWebhookArgs,
            coroutine=_slow_webhook,
        )
    )

    # 1. Concurrent /stream across two independent FastAPI app instances sharing Redis db 2
    slow_fast_1 = FakeStreamingChatModel(
        route_result="simple",
        chunk_delay=0.15,
        chunks=[
            AIMessageChunk(content=[{"type": "text", "text": "replica1-part1 "}]),
            AIMessageChunk(content=[{"type": "text", "text": "replica1-part2"}]),
        ],
    )
    slow_fast_2 = FakeStreamingChatModel(
        route_result="simple",
        chunk_delay=0.15,
        chunks=[AIMessageChunk(content=[{"type": "text", "text": "replica2"}])],
    )
    settings = OpsSettings(
        app_env="local",
        ops_db_dsn=migrated_test_db,
        redis_lock_url=clean_redis_test_db,
        mcp_enabled=False,
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    app_1 = create_app(
        settings=settings,
        model_router=ModelRouter(settings, fast_model=slow_fast_1, main_model=slow_fast_1),
        open_db_pool=True,
        open_redis=True,
    )
    app_2 = create_app(
        settings=settings,
        model_router=ModelRouter(settings, fast_model=slow_fast_2, main_model=slow_fast_2),
        open_db_pool=True,
        open_redis=True,
    )

    async with app_1.router.lifespan_context(app_1), app_2.router.lifespan_context(app_2):
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app_1), base_url="http://api-1") as c1,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app_2), base_url="http://api-2") as c2,
        ):
            tid = "multi-stream-thread"
            t1 = asyncio.create_task(
                c1.post(
                    "/api/v1/chat/stream", json={"thread_id": tid, "message": "안녕"}, headers={"X-User-Id": "EMP-001"}
                )
            )
            await asyncio.sleep(0.06)
            r2 = await c2.post(
                "/api/v1/chat/stream",
                json={"thread_id": tid, "message": "동시 요청"},
                headers={"X-User-Id": "EMP-001"},
            )
            r1 = await t1

            assert r1.status_code == 200
            assert r2.status_code == 409
            assert r2.json()["code"] == "thread_locked"

    # 2. Concurrent /resume across two independent FastAPI app instances -> webhook executes EXACTLY once
    hitl_fast_1 = ScriptedChatModel(route_result="ops_query")
    hitl_main_1 = ScriptedChatModel(
        scripted_responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_multi_wh_1",
                        "name": "send_team_webhook",
                        "args": {"channel_key": "general_affairs", "title": "알림", "message": "1회만 발송"},
                    }
                ],
            ),
            AIMessage(content="알림을 1회 발송했습니다."),
        ]
    )
    hitl_fast_2 = ScriptedChatModel(route_result="ops_query")
    hitl_main_2 = ScriptedChatModel(scripted_responses=[AIMessage(content="인스턴스 2에서 알림을 1회 발송했습니다.")])

    hitl_app_1 = create_app(
        settings=settings,
        model_router=ModelRouter(settings, fast_model=hitl_fast_1, main_model=hitl_main_1),
        extra_tools=[wrapped_webhook],
        open_db_pool=True,
        open_redis=True,
    )
    hitl_app_2 = create_app(
        settings=settings,
        model_router=ModelRouter(settings, fast_model=hitl_fast_2, main_model=hitl_main_2),
        extra_tools=[wrapped_webhook],
        open_db_pool=True,
        open_redis=True,
    )

    async with hitl_app_1.router.lifespan_context(hitl_app_1), hitl_app_2.router.lifespan_context(hitl_app_2):
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=hitl_app_1), base_url="http://api-1") as c1,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=hitl_app_2), base_url="http://api-2") as c2,
        ):
            tid_hitl = "multi-hitl-thread"
            init_resp = await c1.post(
                "/api/v1/chat/stream",
                json={"thread_id": tid_hitl, "message": "알림 보내줘"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert init_resp.status_code == 200
            approvals = [data for name, data in parse_sse_events(init_resp.text) if name == "approval_required"]
            assert len(approvals) == 1
            approval_id = approvals[0]["approval_id"]

            resume_body = {"thread_id": tid_hitl, "approval_id": approval_id, "decision": "approve"}
            res_1, res_2 = await asyncio.gather(
                c1.post("/api/v1/chat/resume", json=resume_body, headers={"X-User-Id": "EMP-001"}),
                c2.post("/api/v1/chat/resume", json=resume_body, headers={"X-User-Id": "EMP-001"}),
            )

            statuses = sorted([res_1.status_code, res_2.status_code])
            assert statuses == [200, 409]
            loser = res_1 if res_1.status_code == 409 else res_2
            assert loser.json()["code"] in ("thread_locked", "hitl_state_conflict")
            assert len(webhook_executions) == 1
            assert webhook_executions[0]["idempotency_key"] == approval_id


@pytest.mark.asyncio
async def test_local_redis_lock_ttl_expiry_recovery_and_heartbeat_lock_lost(
    migrated_test_db: str,
    clean_redis_test_db: str,
) -> None:
    settings = OpsSettings(
        app_env="local",
        ops_db_dsn=migrated_test_db,
        redis_lock_url=clean_redis_test_db,
        mcp_enabled=False,
        langfuse_public_key="",
        langfuse_secret_key="",
    )

    # 1. TTL expiration recovery when a crashed pod fails to release its lock
    short_lock = RedisThreadLock(clean_redis_test_db, ttl_ms=450)
    try:
        stale_lease = await short_lock.try_acquire("ttl-recovery-thread")
        assert stale_lease is not None

        fast_ok = FakeStreamingChatModel(route_result="simple", chunks=[AIMessageChunk(content="복구 완료")])
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fast_ok, main_model=fast_ok),
            open_db_pool=True,
            open_redis=True,
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as client:
                conflict = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "ttl-recovery-thread", "message": "안녕"},
                    headers={"X-User-Id": "EMP-001"},
                )
                assert conflict.status_code == 409
                assert conflict.json()["code"] == "thread_locked"

                await asyncio.sleep(0.6)

                recovered = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "ttl-recovery-thread", "message": "안녕"},
                    headers={"X-User-Id": "EMP-001"},
                )
                assert recovered.status_code == 200
                done_evts = [data for name, data in parse_sse_events(recovered.text) if name == "done"]
                assert len(done_evts) == 1
    finally:
        await short_lock.aclose()

    # 2. Heartbeat ownership loss (CAS=0) against real Redis db 2 emits event: error (lock_lost)
    first_chunk_emitted = asyncio.Event()

    class _SignalingSlowModel(FakeStreamingChatModel):
        async def _astream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            emitted_idx = 0
            async for chunk in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
                yield chunk
                if emitted_idx == 0:
                    first_chunk_emitted.set()
                emitted_idx += 1

    slow_model = _SignalingSlowModel(
        route_result="simple",
        chunk_delay=0.15,
        chunks=[
            AIMessageChunk(content=[{"type": "text", "text": "chunk-1 "}]),
            AIMessageChunk(content=[{"type": "text", "text": "chunk-2 "}]),
            AIMessageChunk(content=[{"type": "text", "text": "chunk-3"}]),
        ],
    )
    app_lost = create_app(
        settings=settings,
        model_router=ModelRouter(settings, fast_model=slow_model, main_model=slow_model),
        open_db_pool=True,
        open_redis=True,
    )
    raw_redis = redis_asyncio.Redis.from_url(clean_redis_test_db, decode_responses=True)
    try:
        async with app_lost.router.lifespan_context(app_lost):
            app_lost.state.runtime.settings = app_lost.state.runtime.settings.model_copy(
                update={
                    "lock_heartbeat_interval_sec": 0.05,
                    "lock_safety_margin_sec": 0.01,
                }
            )

            lost_tid = "live-redis-lock-lost"

            async def _steal_in_redis() -> None:
                await first_chunk_emitted.wait()
                await asyncio.sleep(0.02)
                await raw_redis.set(lock_key_for_thread(lost_tid), "stolen-by-other-pod", px=15_000)

            stealer = asyncio.create_task(_steal_in_redis())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_lost), base_url="http://api") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": lost_tid, "message": "안녕"},
                    headers={"X-User-Id": "EMP-001"},
                )
                await stealer
                metrics_resp = await client.get("/metrics")

            events = parse_sse_events(resp.text)
            err_events = [data for name, data in events if name == "error"]
            assert len(err_events) == 1
            assert err_events[0]["code"] == "lock_lost"
            assert err_events[0]["retryable"] is True
            assert err_events[0]["partial"] is True
            assert not any(name == "done" for name, _ in events)
            # CAS release MUST NOT delete the other pod's stolen token
            assert await raw_redis.get(lock_key_for_thread(lost_tid)) == "stolen-by-other-pod"
            assert "api_lock_lost_total 1.0" in metrics_resp.text
    finally:
        await raw_redis.aclose()


@pytest.mark.asyncio
async def test_local_sigterm_lame_duck_ready_503_and_active_sse_drain(
    migrated_test_db: str,
    clean_redis_test_db: str,
) -> None:
    port = _free_port()
    child_code = """
import os
from langchain_core.messages import AIMessageChunk
from app.ops.config import OpsSettings
from app.ops.llm import ModelRouter
from app.ops.main import create_app
from app.ops.server import create_server
from tests.conftest import FakeStreamingChatModel

settings = OpsSettings(
    app_env="local",
    ops_db_dsn=os.environ["TEST_OPS_DSN"],
    redis_lock_url=os.environ["TEST_REDIS_URL"],
    mcp_enabled=False,
    lame_duck_timeout_sec=2,
    sse_drain_timeout_sec=4,
    bg_drain_timeout_sec=1,
    langfuse_public_key="",
    langfuse_secret_key="",
)
slow_model = FakeStreamingChatModel(
    route_result="simple",
    chunk_delay=0.35,
    chunks=[
        AIMessageChunk(content=[{"type": "text", "text": "drain-1 "}]),
        AIMessageChunk(content=[{"type": "text", "text": "drain-2 "}]),
        AIMessageChunk(content=[{"type": "text", "text": "drain-3"}]),
    ],
)
app = create_app(
    settings=settings,
    model_router=ModelRouter(settings, fast_model=slow_model, main_model=slow_model),
    open_db_pool=True,
    open_redis=True,
)
server = create_server(fastapi_app=app, settings=settings, host="127.0.0.1", port=int(os.environ["TEST_PORT"]))
server.run()
"""
    env = dict(os.environ)
    env["TEST_OPS_DSN"] = migrated_test_db
    env["TEST_REDIS_URL"] = clean_redis_test_db
    env["TEST_PORT"] = str(port)

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child_code,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    err_bytes = await proc.stderr.read() if proc.stderr else b""
                    raise RuntimeError(
                        f"Child server exited prematurely ({proc.returncode}): {err_bytes.decode('utf-8', 'replace')}"
                    )
                try:
                    r = await client.get("/ready")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Local DrainingUvicornServer subprocess did not become ready.")

            tid = "sigterm-drain-thread"
            received_chunks: list[str] = []
            first_token_seen = asyncio.Event()

            async def _consume_active_sse() -> None:
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    json={"thread_id": tid, "message": "드레인 테스트"},
                    headers={"X-User-Id": "EMP-001"},
                ) as stream_resp:
                    assert stream_resp.status_code == 200
                    async for chunk in stream_resp.aiter_text():
                        received_chunks.append(chunk)
                        if "event: token" in chunk:
                            first_token_seen.set()

            active_stream_task = asyncio.create_task(_consume_active_sse())
            await asyncio.wait_for(first_token_seen.wait(), timeout=5.0)

            # Deliver real POSIX SIGTERM to the DrainingUvicornServer child process
            proc.send_signal(signal.SIGTERM)
            await asyncio.sleep(0.15)

            # During timeout_lame_duck (2s), listening socket stays open and serves /ready 503 + /stream 503!
            ready_503 = await client.get("/ready")
            assert ready_503.status_code == 503
            assert ready_503.json()["draining"] is True

            rejected_new = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": "new-during-drain", "message": "신규 요청"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert rejected_new.status_code == 503
            assert rejected_new.json()["code"] == "server_draining"

            # Meanwhile, the already-active SSE stream drains gracefully to completion!
            await asyncio.wait_for(active_stream_task, timeout=6.0)
            events = parse_sse_events("".join(received_chunks))
            assert any(name == "done" for name, _ in events)
            tokens = "".join(data["content"] for name, data in events if name == "token")
            assert tokens == "drain-1 drain-2 drain-3"

        await asyncio.wait_for(proc.wait(), timeout=10.0)

        # Confirm Redis lock was released after graceful drain
        raw_redis = redis_asyncio.Redis.from_url(clean_redis_test_db, decode_responses=True)
        try:
            assert await raw_redis.exists(lock_key_for_thread("sigterm-drain-thread")) == 0
        finally:
            await raw_redis.aclose()
    finally:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=5.0)


# (b) Live api (8000) / api-2 (8003) cross-container verification


@pytest.mark.asyncio
async def test_live_two_replicas_ready_metrics_cross_container_lock_409_and_sigterm_ready_503() -> None:
    api1_url = "http://127.0.0.1:8000"
    api2_url = "http://127.0.0.1:8003"

    async with httpx.AsyncClient(timeout=5.0) as client:
        # 1. Both replicas must be ready (200) and expose Prometheus /metrics
        for name, base in (("api", api1_url), ("api-2", api2_url)):
            ready_resp = await client.get(f"{base}/ready")
            assert ready_resp.status_code == 200, f"{name} /ready failed: {ready_resp.status_code} {ready_resp.text}"
            assert ready_resp.json() == {"status": "ready", "ops_db": "ok", "draining": False}

            metrics_resp = await client.get(f"{base}/metrics")
            assert metrics_resp.status_code == 200
            assert "api_active_sse_connections" in metrics_resp.text

        # 2. Verify PostgreSQL active connection count across 2-replica stack stays within <= 44 / 100
        async with (
            await psycopg.AsyncConnection.connect(_live_ops_db_dsn(), prepare_threshold=None) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT COUNT(*)::int FROM pg_stat_activity WHERE datname = current_database()")
            active_conns = (await cur.fetchone())[0]
            assert active_conns <= 44, f"Expected PG connections <= 44 / 100, got {active_conns}"

        # 3. Cross-container RedisThreadLock 409 verification (lock held in Redis db 0 blocks both 8000 and 8003)
        probe_tid = f"live-cross-replica-{uuid.uuid4().hex[:12]}"
        lock_key = lock_key_for_thread(probe_tid)
        redis_db0 = redis_asyncio.Redis.from_url(_live_redis_lock_url(), decode_responses=True)
        try:
            await redis_db0.set(lock_key, "held-by-peer-replica", px=15_000)
            for base in (api1_url, api2_url):
                conflict_resp = await client.post(
                    f"{base}/api/v1/chat/stream",
                    json={"thread_id": probe_tid, "message": "교차 컨테이너 락 경합 테스트"},
                    headers={"X-User-Id": "EMP-001"},
                )
                assert conflict_resp.status_code == 409
                assert conflict_resp.json()["code"] == "thread_locked"
        finally:
            await redis_db0.delete(lock_key)
            await redis_db0.aclose()

        # 4. Live SIGTERM on api-2 -> /ready immediately transitions to 503 (draining=True) during lame_duck window
        container_name_res = await asyncio.to_thread(
            subprocess.run,
            ["docker", "compose", "--profile", "multi-replica", "ps", "-q", "api-2"],
            capture_output=True,
            text=True,
            check=True,
        )
        api2_cid = container_name_res.stdout.strip()
        assert api2_cid, "api-2 container must be running via `docker compose --profile multi-replica up -d api api-2`"

        try:
            await asyncio.to_thread(subprocess.run, ["docker", "kill", "-s", "SIGTERM", api2_cid], check=True)

            saw_draining_503 = False
            poll_deadline = time.monotonic() + 6.0
            while time.monotonic() < poll_deadline:
                try:
                    r = await client.get(f"{api2_url}/ready", timeout=1.0)
                    if r.status_code == 503 and r.json().get("draining") is True:
                        saw_draining_503 = True
                        break
                except httpx.HTTPError:
                    break
                await asyncio.sleep(0.1)

            assert saw_draining_503, "Expected api-2 /ready to return 503 with draining=True after SIGTERM"
        finally:
            # Wait for lame_duck graceful exit to finish before starting api-2 back up cleanly
            await asyncio.to_thread(
                subprocess.run,
                ["docker", "wait", api2_cid],
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
            await asyncio.to_thread(
                subprocess.run,
                ["docker", "compose", "--profile", "multi-replica", "up", "-d", "api-2"],
                check=True,
                capture_output=True,
                text=True,
            )
            restore_deadline = time.monotonic() + 30.0
            while time.monotonic() < restore_deadline:
                try:
                    r = await client.get(f"{api2_url}/ready", timeout=2.0)
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
            else:
                raise RuntimeError("api-2 did not recover to /ready 200 after SIGTERM test")
