from __future__ import annotations

import logging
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
DEFAULT_LOCK_TTL_MS = 120_000

# SET NX PX 획득과 owner_token 비교 후 DEL 해제를 Lua CAS로 원자 처리해 타 요청의 락 해제를 막는다.
_ACQUIRE_LUA = """
if redis.call("SET", KEYS[1], ARGV[1], "NX", "PX", ARGV[2]) then
    return 1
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


class ThreadLockConflictError(Exception):
    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        super().__init__(f"Thread '{thread_id}' already has an active in-flight request.")


class ThreadLockUnavailableError(RuntimeError):
    """Redis 분산 락 백엔드 연결 실패나 타임아웃 시 발생한다."""


class ThreadLock(Protocol):
    async def try_acquire(self, thread_id: str) -> LockLease | None: ...

    async def release(self, lease: LockLease) -> bool: ...

    async def is_locked(self, thread_id: str) -> bool: ...

    def acquire(self, thread_id: str) -> AbstractAsyncContextManager[LockLease]: ...

    async def aclose(self) -> None: ...


class RedisThreadLock:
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
            self._release_script: Any = register_script(_RELEASE_LUA)
        else:
            self._acquire_script = None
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
        try:
            acquired = await self._eval_lua(
                self._acquire_script,
                _ACQUIRE_LUA,
                key,
                owner_token,
                str(self._ttl_ms),
            )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning(
                "Redis 락 획득 실패 (thread_id=%s): %s",
                thread_id,
                exc,
                extra={"event": "redis_lock_acquire_failed", "thread_id": thread_id},
            )
            raise ThreadLockUnavailableError(f"Failed to acquire distributed lock for thread '{thread_id}'.") from exc

        if int(acquired or 0) != 1:
            return None

        return LockLease(
            thread_id=thread_id,
            owner_token=owner_token,
            ttl_ms=self._ttl_ms,
        )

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
            logger.warning(
                "Redis 락 해제 실패 (thread_id=%s): %s",
                lease.thread_id,
                exc,
                extra={"event": "redis_lock_release_failed", "thread_id": lease.thread_id},
            )
            raise ThreadLockUnavailableError(
                f"Failed to release distributed lock for thread '{lease.thread_id}'."
            ) from exc
        return int(released or 0) == 1

    async def is_locked(self, thread_id: str) -> bool:
        key = lock_key_for_thread(thread_id)
        try:
            exists = await self._client.exists(key)
        except (RedisError, OSError, TimeoutError) as exc:
            raise ThreadLockUnavailableError(f"Failed to inspect distributed lock for thread '{thread_id}'.") from exc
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
    def __init__(self, *, ttl_ms: int = DEFAULT_LOCK_TTL_MS) -> None:
        self._ttl_ms = ttl_ms
        self._owners: dict[str, str] = {}

    async def try_acquire(self, thread_id: str) -> LockLease | None:
        if thread_id in self._owners:
            return None
        owner_token = uuid.uuid4().hex
        self._owners[thread_id] = owner_token
        return LockLease(
            thread_id=thread_id,
            owner_token=owner_token,
            ttl_ms=self._ttl_ms,
        )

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
    # Starlette/anyio 취소 스코프 안에서도 락 해제가 중단되지 않도록 shield로 감싼다.
    with anyio.move_on_after(timeout_sec, shield=True):
        try:
            await thread_lock.release(lease)
        except Exception as exc:  # noqa: BLE001 - 락 해제 실패를 정리 경계에서 격리
            logger.warning(
                "스레드 락 해제 실패 (thread_id=%s): %s",
                lease.thread_id,
                exc,
                extra={"event": "thread_lock_release_failed", "thread_id": lease.thread_id},
            )
