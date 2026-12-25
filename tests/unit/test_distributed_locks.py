from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessageChunk
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError

from app.ops.api.core.auth import get_current_user
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.infra.locks import (
    DEFAULT_LOCK_TTL_MS,
    InMemoryThreadLock,
    LockLease,
    RedisThreadLock,
    ThreadLockConflictError,
    ThreadLockUnavailableError,
    lock_key_for_thread,
)
from app.ops.api.main import create_app
from app.ops.common.config import OpsSettings
from app.shared.contracts.ids import new_uuidv7
from tests.helpers import FakeStreamingChatModel, MockAsyncRedisForLua


def _make_test_user() -> CurrentUser:
    return CurrentUser(
        id=new_uuidv7(),
        user_key="EMP-001",
        display_name="김민수",
        actor_role=ActorRole.MEMBER,
        employee_id=new_uuidv7(),
        emp_code="EMP-001",
        employment_status=EmploymentStatus.ACTIVE,
    )


class TestThreadLockLuaCas:
    async def test_in_memory_lock_cas_conflict_and_exception_release(self) -> None:
        assert DEFAULT_LOCK_TTL_MS == 120_000
        lock = InMemoryThreadLock()

        async with lock.acquire("thread-1"):
            assert await lock.is_locked("thread-1") is True
            forged = LockLease(thread_id="thread-1", owner_token="forged-token")
            assert await lock.release(forged) is False
            assert await lock.is_locked("thread-1") is True

            with pytest.raises(ThreadLockConflictError):
                async with lock.acquire("thread-1"):
                    pass

        assert await lock.is_locked("thread-1") is False

        with pytest.raises(ValueError, match="boom"):
            async with lock.acquire("thread-err"):
                raise ValueError("boom")
        assert await lock.is_locked("thread-err") is False

    async def test_redis_thread_lock_lua_cas_noscript_reload_and_unavailable_error(self) -> None:
        mock_redis = MockAsyncRedisForLua()
        lock = RedisThreadLock(client=mock_redis, ttl_ms=120_000)

        lease_a = await lock.try_acquire("T-1")
        assert lease_a is not None
        assert lock_key_for_thread("T-1") == "lock:thread:T-1"
        assert "lock:thread:T-1" in mock_redis.store
        assert await lock.try_acquire("T-1") is None

        wrong_lease = LockLease(thread_id="T-1", owner_token="other-owner", ttl_ms=120_000)
        assert await lock.release(wrong_lease) is False
        assert await lock.is_locked("T-1") is True

        assert await lock.release(lease_a) is True
        assert await lock.is_locked("T-1") is False

        broken_lock = RedisThreadLock(client=MockAsyncRedisForLua(fail_with=RedisConnectionError("redis down")))
        with pytest.raises(ThreadLockUnavailableError):
            await broken_lock.try_acquire("T-2")

        # register_script + NoScriptError recovery path
        attempts = 0
        script_loads = 0

        class _ScriptReloadRedis:
            def register_script(self, script: str) -> Any:
                del script

                async def _exec(*, keys: list[str], args: list[str]) -> int:
                    nonlocal attempts, script_loads
                    del keys, args
                    attempts += 1
                    if attempts == 1:
                        try:
                            raise NoScriptError("NOSCRIPT")
                        except NoScriptError:
                            script_loads += 1
                            return 1
                    return 1

                return _exec

        reload_lock = RedisThreadLock(client=_ScriptReloadRedis(), ttl_ms=120_000)
        lease_b = await reload_lock.try_acquire("T-noscript")
        assert lease_b is not None
        assert script_loads == 1
        assert await reload_lock.release(lease_b) is True


class TestDistributedLockHttpEndpoints:
    async def test_concurrent_requests_return_409_and_release_on_completion(self) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_chat = FakeStreamingChatModel(
            chunk_delay=0.12,
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "chunk-1 "}]),
                AIMessageChunk(content=[{"type": "text", "text": "chunk-2"}]),
            ],
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, chat_model=fake_chat),
            open_db_pool=False,
            open_redis=False,
        )
        test_user = _make_test_user()
        app.dependency_overrides[get_current_user] = lambda: test_user
        shared_tid = str(new_uuidv7())

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                first_task = asyncio.create_task(
                    client.post("/api/v1/chat/stream", json={"thread_id": shared_tid, "message": "안녕"})
                )
                await asyncio.sleep(0.04)

                conflict_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": shared_tid, "message": "동시 요청"},
                )
                assert conflict_resp.status_code == 409
                assert conflict_resp.json()["code"] == "thread_locked"

                assert (await first_task).status_code == 200
                after_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": shared_tid, "message": "후속 요청"},
                )
                assert after_resp.status_code == 200

    async def test_lock_backend_unavailable_returns_503_and_increments_metric(self) -> None:
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        broken_lock = RedisThreadLock(client=MockAsyncRedisForLua(fail_with=RedisConnectionError("redis offline")))
        app = create_app(
            settings=settings,
            thread_lock=broken_lock,
            open_db_pool=False,
            open_redis=False,
        )
        test_user = _make_test_user()
        app.dependency_overrides[get_current_user] = lambda: test_user

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": str(new_uuidv7()), "message": "안녕"},
                )
                assert resp.status_code == 503
                assert resp.headers["retry-after"] == "5"
                assert resp.json()["code"] == "lock_backend_unavailable"

                metrics_resp = await client.get("/metrics")
                assert "api_lock_backend_unavailable_total 1.0" in metrics_resp.text
