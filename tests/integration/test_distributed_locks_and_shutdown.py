from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
import time
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.tools import StructuredTool
from pydantic import BaseModel
from redis import asyncio as redis_asyncio

from app.ops.api.chat.agent.tools import wrap_send_team_webhook_tool
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.infra.locks import RedisThreadLock, lock_key_for_thread
from app.ops.api.main import create_app
from app.ops.common.config import OpsSettings
from tests.conftest import FakeStreamingChatModel
from tests.helpers import ScriptedChatModel, parse_sse_events


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_concurrent_stream_409_hitl_resume_once_and_ttl_recovery(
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
        await asyncio.sleep(0.2)
        webhook_executions.append({"channel_key": channel_key, "idempotency_key": idempotency_key})
        return json.dumps({"status": "mock_sent", "idempotency_key": idempotency_key})

    wrapped_webhook = wrap_send_team_webhook_tool(
        StructuredTool(
            name="send_team_webhook", description="slow webhook", args_schema=_RawWebhookArgs, coroutine=_slow_webhook
        )
    )

    settings = OpsSettings(
        _env_file=None,
        app_env="local",
        ops_db_dsn=migrated_test_db,
        redis_lock_url=clean_redis_test_db,
        mcp_enabled=False,
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    slow_1 = FakeStreamingChatModel(
        chunk_delay=0.15, chunks=[AIMessageChunk(content="r1-1 "), AIMessageChunk(content="r1-2")]
    )
    slow_2 = FakeStreamingChatModel(chunk_delay=0.15, chunks=[AIMessageChunk(content="r2")])
    app_1 = create_app(
        settings=settings, model_router=ModelRouter(settings, chat_model=slow_1), open_db_pool=True, open_redis=True
    )
    app_2 = create_app(
        settings=settings, model_router=ModelRouter(settings, chat_model=slow_2), open_db_pool=True, open_redis=True
    )

    async with app_1.router.lifespan_context(app_1), app_2.router.lifespan_context(app_2):
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app_1), base_url="http://api-a") as c1,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app_2), base_url="http://api-b") as c2,
        ):
            tid = "multi-stream-thread"
            t1 = asyncio.create_task(
                c1.post(
                    "/api/v1/chat/stream", json={"thread_id": tid, "message": "안녕"}, headers={"X-User-Id": "EMP-001"}
                )
            )
            await asyncio.sleep(0.06)
            r2 = await c2.post(
                "/api/v1/chat/stream", json={"thread_id": tid, "message": "동시 요청"}, headers={"X-User-Id": "EMP-001"}
            )
            r1 = await t1
            assert r1.status_code == 200
            assert r2.status_code == 409 and r2.json()["code"] == "thread_locked"

    # Concurrent /resume -> webhook executes EXACTLY once
    hitl_chat_1 = ScriptedChatModel(
        scripted_responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_multi_wh_1",
                        "name": "send_team_webhook",
                        "args": {"channel_key": "general_affairs", "title": "알림", "message": "1회"},
                    }
                ],
            ),
            AIMessage(content="알림을 1회 발송했습니다."),
        ]
    )
    hitl_chat_2 = ScriptedChatModel(scripted_responses=[AIMessage(content="인스턴스 2에서 알림을 1회 발송했습니다.")])
    hitl_app_1 = create_app(
        settings=settings,
        model_router=ModelRouter(settings, chat_model=hitl_chat_1),
        extra_tools=[wrapped_webhook],
        open_db_pool=True,
        open_redis=True,
    )
    hitl_app_2 = create_app(
        settings=settings,
        model_router=ModelRouter(settings, chat_model=hitl_chat_2),
        extra_tools=[wrapped_webhook],
        open_db_pool=True,
        open_redis=True,
    )

    async with hitl_app_1.router.lifespan_context(hitl_app_1), hitl_app_2.router.lifespan_context(hitl_app_2):
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=hitl_app_1), base_url="http://api-a") as c1,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=hitl_app_2), base_url="http://api-b") as c2,
        ):
            tid_hitl = "multi-hitl-thread"
            init_resp = await c1.post(
                "/api/v1/chat/stream",
                json={"thread_id": tid_hitl, "message": "알림 보내줘"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert init_resp.status_code == 200
            approval_id = next(d for n, d in parse_sse_events(init_resp.text) if n == "approval_required")[
                "approval_id"
            ]

            resume_body = {"thread_id": tid_hitl, "approval_id": approval_id, "decision": "approve"}
            res_1, res_2 = await asyncio.gather(
                c1.post("/api/v1/chat/resume", json=resume_body, headers={"X-User-Id": "EMP-001"}),
                c2.post("/api/v1/chat/resume", json=resume_body, headers={"X-User-Id": "EMP-001"}),
            )
            assert sorted([res_1.status_code, res_2.status_code]) == [200, 409]
            assert len(webhook_executions) == 1 and webhook_executions[0]["idempotency_key"] == approval_id

    # TTL expiration recovery when a crashed pod fails to release its lock
    short_lock = RedisThreadLock(clean_redis_test_db, ttl_ms=450)
    try:
        assert await short_lock.try_acquire("ttl-recovery-thread") is not None
        ok_chat = FakeStreamingChatModel(chunks=[AIMessageChunk(content="복구 완료")])
        app_ttl = create_app(
            settings=settings,
            model_router=ModelRouter(settings, chat_model=ok_chat),
            open_db_pool=True,
            open_redis=True,
        )
        async with app_ttl.router.lifespan_context(app_ttl):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_ttl), base_url="http://api") as client:
                c_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "ttl-recovery-thread", "message": "안녕"},
                    headers={"X-User-Id": "EMP-001"},
                )
                assert c_resp.status_code == 409 and c_resp.json()["code"] == "thread_locked"
                await asyncio.sleep(0.6)
                r_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "ttl-recovery-thread", "message": "안녕"},
                    headers={"X-User-Id": "EMP-001"},
                )
                assert r_resp.status_code == 200
                assert any(n == "done" for n, _ in parse_sse_events(r_resp.text))
    finally:
        await short_lock.aclose()


@pytest.mark.asyncio
async def test_local_sigterm_lame_duck_ready_503_and_active_sse_drain(
    migrated_test_db: str,
    clean_redis_test_db: str,
) -> None:
    port = _free_port()
    child_code = """
import os
from langchain_core.messages import AIMessageChunk
from app.ops.common.config import OpsSettings
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.main import create_app
from app.ops.api.server import create_server
from tests.conftest import FakeStreamingChatModel

settings = OpsSettings(
    _env_file=None,
    app_env="local",
    ops_db_dsn=os.environ["TEST_OPS_DSN"],
    redis_lock_url=os.environ["TEST_REDIS_URL"],
    mcp_enabled=False,
    lame_duck_timeout_sec=2,
    sse_drain_timeout_sec=4,
    langfuse_public_key="",
    langfuse_secret_key="",
)
slow_model = FakeStreamingChatModel(
    chunk_delay=0.35,
    chunks=[
        AIMessageChunk(content=[{"type": "text", "text": "drain-1 "}]),
        AIMessageChunk(content=[{"type": "text", "text": "drain-2 "}]),
        AIMessageChunk(content=[{"type": "text", "text": "drain-3"}]),
    ],
)
app = create_app(
    settings=settings,
    model_router=ModelRouter(settings, chat_model=slow_model),
    open_db_pool=True,
    open_redis=True,
)
server = create_server(fastapi_app=app, settings=settings, host="127.0.0.1", port=int(os.environ["TEST_PORT"]))
server.run()
"""
    env = {
        **os.environ,
        "TEST_OPS_DSN": migrated_test_db,
        "TEST_REDIS_URL": clean_redis_test_db,
        "TEST_PORT": str(port),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", child_code, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    err_bytes = await proc.stderr.read() if proc.stderr else b""
                    raise RuntimeError(
                        f"Child exited prematurely ({proc.returncode}): {err_bytes.decode('utf-8', 'replace')}"
                    )
                try:
                    if (await client.get("/ready")).status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Local DrainingUvicornServer did not become ready.")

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

            proc.send_signal(signal.SIGTERM)
            await asyncio.sleep(0.15)

            ready_503 = await client.get("/ready")
            assert ready_503.status_code == 503 and ready_503.json()["draining"] is True

            rejected_new = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": "new-during-drain", "message": "신규 요청"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert rejected_new.status_code == 503 and rejected_new.json()["code"] == "server_draining"

            await asyncio.wait_for(active_stream_task, timeout=6.0)
            events = parse_sse_events("".join(received_chunks))
            assert any(n == "done" for n, _ in events)
            assert "".join(d["content"] for n, d in events if n == "token") == "drain-1 drain-2 drain-3"

        await asyncio.wait_for(proc.wait(), timeout=10.0)
        raw_redis = redis_asyncio.Redis.from_url(clean_redis_test_db, decode_responses=True)
        try:
            assert await raw_redis.exists(lock_key_for_thread(tid)) == 0
        finally:
            await raw_redis.aclose()
    finally:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=5.0)
