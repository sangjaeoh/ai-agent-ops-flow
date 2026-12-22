from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

import anyio
from redis import asyncio as redis_asyncio
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

LOCK_KEY_PREFIX = "lock:thread:"
DEFAULT_LOCK_TTL_MS = 30_000
DEFAULT_HEARTBEAT_INTERVAL_SEC = 10.0
DEFAULT_LOCK_SAFETY_MARGIN_SEC = 5.0
DEFAULT_MAX_CONSECUTIVE_RENEW_FAILURES = 2

_ACQUIRE_LUA = """
if redis.call("SET", KEYS[1], ARGV[1], "NX", "PX", ARGV[2]) then
    return 1
end
return 0
"""

_RENEW_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("PEXPIRE", KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""


def lock_key_for_thread(thread_id: str) -> str:
    return f"{LOCK_KEY_PREFIX}{thread_id}"


@dataclass
class LockLease:
    thread_id: str
    owner_token: str
    ttl_ms: int = DEFAULT_LOCK_TTL_MS
    acquired_monotonic: float = 0.0
    lease_deadline: float = 0.0


class ThreadLockConflictError(Exception):
    """진행 중인 요청이 이미 논블로킹 스레드 락을 보유하고 있을 때 발생한다."""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        super().__init__(f"Thread '{thread_id}' already has an active in-flight request.")


class ThreadLockUnavailableError(RuntimeError):
    """Redis 분산 락 백엔드에 연결할 수 없거나 타임아웃이 발생할 때 발생한다."""


class ThreadLock(Protocol):
    async def try_acquire(self, thread_id: str) -> LockLease | None: ...

    async def renew(self, lease: LockLease) -> bool: ...

    async def release(self, lease: LockLease) -> bool: ...

    async def is_locked(self, thread_id: str) -> bool: ...

    def acquire(self, thread_id: str) -> AbstractAsyncContextManager[LockLease]: ...

    async def aclose(self) -> None: ...


class RedisThreadLock:
    """Redis Lua CAS 기반 분산 논블로킹 스레드 락(`lock:thread:{thread_id}`)."""

    def __init__(
        self,
        redis_url: str | None = None,
        *,
        client: Any | None = None,
        ttl_ms: int = DEFAULT_LOCK_TTL_MS,
        socket_connect_timeout: float = 2.0,
        socket_timeout: float = 2.0,
    ) -> None:
        self._ttl_ms = ttl_ms
        self._owns_client = client is None
        if client is not None:
            self._client: Any = client
        elif redis_url:
            self._client = redis_asyncio.Redis.from_url(
                redis_url,
                socket_connect_timeout=socket_connect_timeout,
                socket_timeout=socket_timeout,
                decode_responses=True,
            )
        else:
            raise ValueError("Either redis_url or client must be provided.")
        register_script = getattr(self._client, "register_script", None)
        if callable(register_script):
            self._acquire_script: Any = register_script(_ACQUIRE_LUA)
            self._renew_script: Any = register_script(_RENEW_LUA)
            self._release_script: Any = register_script(_RELEASE_LUA)
        else:
            self._acquire_script = None
            self._renew_script = None
            self._release_script = None

    @property
    def ttl_ms(self) -> int:
        return self._ttl_ms

    async def _eval_lua(self, script: Any | None, raw_lua: str, key: str, *args: str) -> Any:
        if script is not None:
            return await script(keys=[key], args=list(args))
        return await self._client.eval(raw_lua, 1, key, *args)

    async def try_acquire(self, thread_id: str) -> LockLease | None:
        key = lock_key_for_thread(thread_id)
        owner_token = uuid.uuid4().hex
        now = time.monotonic()
        try:
            acquired = await self._eval_lua(
                self._acquire_script,
                _ACQUIRE_LUA,
                key,
                owner_token,
                str(self._ttl_ms),
            )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis 락 획득 실패 (thread_id=%s): %s", thread_id, exc)
            raise ThreadLockUnavailableError(
                f"Failed to acquire distributed lock for thread '{thread_id}'."
            ) from exc

        if int(acquired or 0) != 1:
            return None

        return LockLease(
            thread_id=thread_id,
            owner_token=owner_token,
            ttl_ms=self._ttl_ms,
            acquired_monotonic=now,
            lease_deadline=now + (self._ttl_ms / 1000.0),
        )

    async def renew(self, lease: LockLease) -> bool:
        key = lock_key_for_thread(lease.thread_id)
        try:
            renewed = await self._eval_lua(
                self._renew_script,
                _RENEW_LUA,
                key,
                lease.owner_token,
                str(lease.ttl_ms),
            )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis 락 갱신 실패 (thread_id=%s): %s", lease.thread_id, exc)
            raise ThreadLockUnavailableError(
                f"Failed to renew distributed lock for thread '{lease.thread_id}'."
            ) from exc
        return int(renewed or 0) == 1

    async def release(self, lease: LockLease) -> bool:
        key = lock_key_for_thread(lease.thread_id)
        try:
            released = await self._eval_lua(
                self._release_script,
                _RELEASE_LUA,
                key,
                lease.owner_token,
            )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning("Redis 락 해제 실패 (thread_id=%s): %s", lease.thread_id, exc)
            raise ThreadLockUnavailableError(
                f"Failed to release distributed lock for thread '{lease.thread_id}'."
            ) from exc
        return int(released or 0) == 1

    async def is_locked(self, thread_id: str) -> bool:
        key = lock_key_for_thread(thread_id)
        try:
            exists = await self._client.exists(key)
        except (RedisError, OSError, TimeoutError) as exc:
            raise ThreadLockUnavailableError(
                f"Failed to inspect distributed lock for thread '{thread_id}'."
            ) from exc
        return int(exists or 0) > 0

    @asynccontextmanager
    async def acquire(self, thread_id: str) -> AsyncIterator[LockLease]:
        lease = await self.try_acquire(thread_id)
        if lease is None:
            raise ThreadLockConflictError(thread_id)
        try:
            yield lease
        finally:
            await self.release(lease)

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()


class InMemoryThreadLock:
    """Redis 없이 결정적 단위 테스트를 실행할 때 쓰는 인메모리 CAS 스레드 락."""

    def __init__(self, *, ttl_ms: int = DEFAULT_LOCK_TTL_MS) -> None:
        self._ttl_ms = ttl_ms
        self._owners: dict[str, str] = {}

    async def try_acquire(self, thread_id: str) -> LockLease | None:
        if thread_id in self._owners:
            return None
        owner_token = uuid.uuid4().hex
        now = time.monotonic()
        self._owners[thread_id] = owner_token
        return LockLease(
            thread_id=thread_id,
            owner_token=owner_token,
            ttl_ms=self._ttl_ms,
            acquired_monotonic=now,
            lease_deadline=now + (self._ttl_ms / 1000.0),
        )

    async def renew(self, lease: LockLease) -> bool:
        return self._owners.get(lease.thread_id) == lease.owner_token

    async def release(self, lease: LockLease) -> bool:
        if self._owners.get(lease.thread_id) != lease.owner_token:
            return False
        del self._owners[lease.thread_id]
        return True

    async def is_locked(self, thread_id: str) -> bool:
        return thread_id in self._owners

    @asynccontextmanager
    async def acquire(self, thread_id: str) -> AsyncIterator[LockLease]:
        lease = await self.try_acquire(thread_id)
        if lease is None:
            raise ThreadLockConflictError(thread_id)
        try:
            yield lease
        finally:
            await self.release(lease)

    async def aclose(self) -> None:
        return None


async def release_lock_bounded(
    thread_lock: ThreadLock,
    lease: LockLease,
    *,
    timeout_sec: float = 2.0,
) -> None:
    """Starlette/anyio 취소 스코프 하에서도 제한 시간 내 분산 락 해제를 보장한다."""
    with anyio.move_on_after(timeout_sec, shield=True):
        try:
            await thread_lock.release(lease)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "스레드 락 해제 실패 (thread_id=%s): %s",
                lease.thread_id,
                exc,
            )


async def run_lock_heartbeat(
    thread_lock: ThreadLock,
    lease: LockLease,
    *,
    lock_lost_event: asyncio.Event,
    stop_event: asyncio.Event,
    interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
    safety_margin_sec: float = DEFAULT_LOCK_SAFETY_MARGIN_SEC,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_RENEW_FAILURES,
) -> None:
    """분산 락 리스를 주기적으로 갱신하고 상실 시 단조 시계 기준으로 자체 펜싱한다."""
    consecutive_failures = 0

    while not stop_event.is_set():
        remaining_before_fence = (lease.lease_deadline - safety_margin_sec) - time.monotonic()
        if remaining_before_fence <= 0:
            logger.warning("스레드 락 단조 시계 펜스 도달 (thread_id=%s)", lease.thread_id)
            lock_lost_event.set()
            return

        if consecutive_failures > 0:
            wait_sec = min(interval_sec, 2.0, remaining_before_fence)
        else:
            wait_sec = min(interval_sec, remaining_before_fence)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
            return
        except TimeoutError:
            pass

        if stop_event.is_set():
            return

        if time.monotonic() >= lease.lease_deadline - safety_margin_sec:
            logger.warning("갱신 직전 스레드 락 펜스 만료 (thread_id=%s)", lease.thread_id)
            lock_lost_event.set()
            return

        attempt_started = time.monotonic()
        renew_timeout = (lease.lease_deadline - safety_margin_sec) - attempt_started
        if renew_timeout <= 0:
            logger.warning("갱신 시작 시점 스레드 락 펜스 도달 (thread_id=%s)", lease.thread_id)
            lock_lost_event.set()
            return
        try:
            renewed = await asyncio.wait_for(thread_lock.renew(lease), timeout=renew_timeout)
        except (ThreadLockUnavailableError, OSError, TimeoutError) as exc:
            consecutive_failures += 1
            logger.warning(
                "스레드 락 하트비트 실패 (%d/%d, thread_id=%s): %s",
                consecutive_failures,
                max_consecutive_failures,
                lease.thread_id,
                exc,
            )
            if (
                consecutive_failures >= max_consecutive_failures
                or time.monotonic() >= lease.lease_deadline - safety_margin_sec
            ):
                lock_lost_event.set()
                return
            continue

        if not renewed:
            logger.warning("스레드 락 소유권 상실 (CAS=0, thread_id=%s)", lease.thread_id)
            lock_lost_event.set()
            return

        consecutive_failures = 0
        lease.lease_deadline = attempt_started + (lease.ttl_ms / 1000.0)
