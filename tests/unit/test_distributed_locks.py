from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from langchain_core.messages import AIMessageChunk
from redis.exceptions import ConnectionError as RedisConnectionError

from app.ops.config import OpsSettings
from app.ops.llm import ModelRouter
from app.ops.locks import (
    InMemoryThreadLock,
    LockLease,
    RedisThreadLock,
    ThreadLockConflictError,
    ThreadLockUnavailableError,
    lock_key_for_thread,
    run_lock_heartbeat,
)
from app.ops.main import create_app
from tests.conftest import FakeStreamingChatModel
from tests.helpers import MockAsyncRedisForLua, parse_sse_events


class TestAsyncThreadLocksAndHeartbeat:
    async def test_in_memory_lock_conflict_cas_and_exception_release(self) -> None:
        lock = InMemoryThreadLock()

        async with lock.acquire("thread-1") as lease_1:
            assert await lock.is_locked("thread-1") is True
            assert await lock.renew(lease_1) is True

            # Wrong owner token cannot renew or release
            forged = LockLease(thread_id="thread-1", owner_token="forged-token")
            assert await lock.renew(forged) is False
            assert await lock.release(forged) is False
            assert await lock.is_locked("thread-1") is True

            with pytest.raises(ThreadLockConflictError):
                async with lock.acquire("thread-1"):
                    pass

            async with lock.acquire("thread-2"):
                assert await lock.is_locked("thread-2") is True
            assert await lock.is_locked("thread-2") is False

        assert await lock.is_locked("thread-1") is False

        with pytest.raises(ValueError, match="boom"):
            async with lock.acquire("thread-err"):
                raise ValueError("boom")
        assert await lock.is_locked("thread-err") is False

    async def test_redis_thread_lock_lua_cas_and_unavailable_error(self) -> None:
        mock_redis = MockAsyncRedisForLua()
        lock = RedisThreadLock(client=mock_redis, ttl_ms=30_000)

        lease_a = await lock.try_acquire("T-1")
        assert lease_a is not None
        assert lock_key_for_thread("T-1") == "lock:thread:T-1"
        assert "lock:thread:T-1" in mock_redis.store

        # Second acquire conflicts -> None
        assert await lock.try_acquire("T-1") is None

        # Valid renew succeeds
        assert await lock.renew(lease_a) is True

        # Wrong owner token fails CAS renew and release without deleting T-1
        wrong_lease = LockLease(thread_id="T-1", owner_token="other-owner", ttl_ms=30_000)
        assert await lock.renew(wrong_lease) is False
        assert await lock.release(wrong_lease) is False
        assert await lock.is_locked("T-1") is True

        # Valid owner release succeeds
        assert await lock.release(lease_a) is True
        assert await lock.is_locked("T-1") is False

        # Redis failure raises ThreadLockUnavailableError (distinct from conflict)
        broken_lock = RedisThreadLock(
            client=MockAsyncRedisForLua(fail_with=RedisConnectionError("redis down"))
        )
        with pytest.raises(ThreadLockUnavailableError):
            await broken_lock.try_acquire("T-2")

    async def test_heartbeat_triggers_lock_lost_on_cas_zero_consecutive_failures_and_deadline_fence(self) -> None:
        # 1. CAS 0 ownership loss
        mock_redis = MockAsyncRedisForLua()
        lock = RedisThreadLock(client=mock_redis, ttl_ms=30_000)
        lease = await lock.try_acquire("T-cas0")
        assert lease is not None
        # Simulate another pod overwriting the key after expiry
        mock_redis.store["lock:thread:T-cas0"] = ("stolen-token", 30_000)

        lost_1 = asyncio.Event()
        stop_1 = asyncio.Event()
        await asyncio.wait_for(
            run_lock_heartbeat(
                lock,
                lease,
                lock_lost_event=lost_1,
                stop_event=stop_1,
                interval_sec=0.02,
                safety_margin_sec=0.01,
            ),
            timeout=1.0,
        )
        assert lost_1.is_set()

        # 2. Two consecutive Redis failures trigger lock_lost
        class FlakyLock(InMemoryThreadLock):
            def __init__(self) -> None:
                super().__init__(ttl_ms=30_000)
                self.renew_calls = 0

            async def renew(self, _lease: LockLease) -> bool:
                self.renew_calls += 1
                raise ThreadLockUnavailableError("timeout")

        flaky = FlakyLock()
        lease_2 = await flaky.try_acquire("T-flaky")
        assert lease_2 is not None
        lost_2 = asyncio.Event()
        stop_2 = asyncio.Event()
        await asyncio.wait_for(
            run_lock_heartbeat(
                flaky,
                lease_2,
                lock_lost_event=lost_2,
                stop_event=stop_2,
                interval_sec=0.02,
                safety_margin_sec=0.01,
                max_consecutive_failures=2,
            ),
            timeout=1.0,
        )
        assert lost_2.is_set()
        assert flaky.renew_calls == 2

        # 3. Monotonic deadline safety fence triggers immediately without even calling renew
        expired_lease = LockLease(
            thread_id="T-fence",
            owner_token="tok",
            ttl_ms=30_000,
            acquired_monotonic=time.monotonic() - 26.0,
            lease_deadline=time.monotonic() + 2.0,  # within 5.0s safety margin
        )
        lost_3 = asyncio.Event()
        stop_3 = asyncio.Event()
        await asyncio.wait_for(
            run_lock_heartbeat(
                InMemoryThreadLock(),
                expired_lease,
                lock_lost_event=lost_3,
                stop_event=stop_3,
                interval_sec=10.0,
                safety_margin_sec=5.0,
            ),
            timeout=1.0,
        )
        assert lost_3.is_set()

        # 4. Hanging/stalled renew() MUST still trip the monotonic deadline fence on time
        class HangingRenewLock(InMemoryThreadLock):
            async def renew(self, _lease: LockLease) -> bool:
                await asyncio.sleep(5.0)
                return True

        hanging_lock = HangingRenewLock(ttl_ms=500)
        hanging_lease = await hanging_lock.try_acquire("T-hang")
        assert hanging_lease is not None
        lost_4 = asyncio.Event()
        stop_4 = asyncio.Event()
        started = time.monotonic()
        await asyncio.wait_for(
            run_lock_heartbeat(
                hanging_lock,
                hanging_lease,
                lock_lost_event=lost_4,
                stop_event=stop_4,
                interval_sec=0.05,
                safety_margin_sec=0.2,
            ),
            timeout=1.0,
        )
        assert lost_4.is_set()
        assert (time.monotonic() - started) < 0.8


class TestDistributedLockHttpEndpoints:
    async def test_concurrent_requests_same_thread_return_409_structured_error_and_release(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            chunk_delay=0.15,
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "chunk-1 "}]),
                AIMessageChunk(content=[{"type": "text", "text": "chunk-2"}]),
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
                first_task = asyncio.create_task(
                    client.post(
                        "/api/v1/chat/stream",
                        json={"thread_id": "shared-thread", "message": "안녕"},
                    )
                )
                await asyncio.sleep(0.05)

                conflict_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "shared-thread", "message": "동시 요청"},
                )
                assert conflict_resp.status_code == 409
                body = conflict_resp.json()
                assert body["code"] == "thread_locked"
                assert "shared-thread" in body["detail"]

                first_resp = await first_task
                assert first_resp.status_code == 200

                after_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "shared-thread", "message": "후속 요청"},
                )
                assert after_resp.status_code == 200

    async def test_lock_backend_unavailable_returns_503_and_increments_metric(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        broken_lock = RedisThreadLock(
            client=MockAsyncRedisForLua(fail_with=RedisConnectionError("redis offline"))
        )
        app = create_app(
            settings=settings,
            thread_lock=broken_lock,
            open_db_pool=False,
            open_redis=False,
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "redis-down-thread", "message": "안녕"},
                )
                assert resp.status_code == 503
                assert resp.headers["retry-after"] == "5"
                assert resp.json()["code"] == "lock_backend_unavailable"

                metrics_resp = await client.get("/metrics")
                assert metrics_resp.status_code == 200
                assert "api_lock_backend_unavailable_total 1.0" in metrics_resp.text

    async def test_lock_lost_mid_stream_cancels_child_task_and_emits_structured_error(self) -> None:
        settings = OpsSettings(app_env="local", langfuse_public_key="", langfuse_secret_key="")
        mock_redis = MockAsyncRedisForLua()
        lock = RedisThreadLock(client=mock_redis, ttl_ms=30_000)

        fake_fast = FakeStreamingChatModel(
            route_result="simple",
            chunk_delay=0.12,
            chunks=[
                AIMessageChunk(content=[{"type": "text", "text": "part-1 "}]),
                AIMessageChunk(content=[{"type": "text", "text": "part-2 "}]),
                AIMessageChunk(content=[{"type": "text", "text": "part-3"}]),
            ],
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fake_fast, main_model=fake_fast),
            thread_lock=lock,
            open_db_pool=False,
            open_redis=False,
        )

        async with app.router.lifespan_context(app):
            app.state.runtime.settings = app.state.runtime.settings.model_copy(
                update={
                    "lock_heartbeat_interval_sec": 0.04,
                    "lock_safety_margin_sec": 0.01,
                }
            )

            async def steal_lock() -> None:
                await asyncio.sleep(0.16)
                mock_redis.store["lock:thread:lost-thread"] = ("other-pod-owner", 30_000)

            steal_task = asyncio.create_task(steal_lock())
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"thread_id": "lost-thread", "message": "안녕"},
                )
                await steal_task
                metrics_resp = await client.get("/metrics")

        assert resp.status_code == 200
        events = parse_sse_events(resp.text)
        err_events = [data for name, data in events if name == "error"]
        assert len(err_events) == 1
        assert err_events[0]["code"] == "lock_lost"
        assert err_events[0]["retryable"] is True
        assert err_events[0]["partial"] is True
        assert not any(name == "done" for name, _ in events)
        # Other pod's lock MUST NOT have been deleted by our release!
        assert mock_redis.store["lock:thread:lost-thread"][0] == "other-pod-owner"
        assert "api_lock_lost_total 1.0" in metrics_resp.text
