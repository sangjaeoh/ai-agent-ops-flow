from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from fastapi import status
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ops.chat.agent.graph import build_ops_graph
from app.ops.core.auth import validate_auth_settings
from app.ops.core.config import OpsSettings
from app.ops.core.metrics import MetricsRegistry
from app.ops.infra.llm import ModelRouter
from app.ops.infra.locks import InMemoryThreadLock, RedisThreadLock, ThreadLock
from app.ops.infra.mcp_client import McpClient
from app.ops.infra.observability import ObservabilityManager
from app.ops.infra.retrieval_client import RetrievalClient
from app.shared.db.pool import create_langgraph_pool
from app.shared.db.sqlalchemy import (
    create_async_pg_engine,
    create_session_factory,
    probe_engine_startup,
)
from app.shared.http.errors import ApiError
from app.shared.runtime.logging import configure_logging

logger = logging.getLogger(__name__)

OBS_SHUTDOWN_TIMEOUT_SEC = 3.0


async def run_bounded_obs_shutdown(
    obs: ObservabilityManager,
    *,
    timeout_sec: float = OBS_SHUTDOWN_TIMEOUT_SEC,
) -> bool:
    """동기 Langfuse 종료 호출을 데몬 스레드로 격리해 제한 시간 안에 종료한다."""
    if not obs.enabled:
        return True
    loop = asyncio.get_running_loop()
    done_event = asyncio.Event()

    def _worker() -> None:
        try:
            obs.shutdown()
        finally:
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(done_event.set)

    thread = threading.Thread(target=_worker, name="langfuse-shutdown", daemon=True)
    thread.start()
    try:
        await asyncio.wait_for(done_event.wait(), timeout=timeout_sec)
        return True
    except TimeoutError:
        logger.warning(
            "Langfuse 관측 종료가 %.1f초 상한을 초과해 데몬 플러시를 중단함",
            timeout_sec,
            extra={"event": "langfuse_shutdown_timeout"},
        )
        return False


@dataclass
class OpsRuntime:
    """`api` 프로세스의 영속 런타임 컨테이너.

    `create_app()` 시점에 1회 생성되어 `app.state.runtime`에 영구 부착되며,
    `lifespan()`은 동일 인스턴스를 in-place 초기화·종료한다.
    영구 드레인 상태(`is_draining`, `drain_event`, `sse_cancel_event`)는 절대 재할당하지 않는다.
    """

    settings: OpsSettings
    metrics: MetricsRegistry = field(default_factory=MetricsRegistry)
    is_draining: bool = False
    drain_event: asyncio.Event = field(default_factory=asyncio.Event)
    sse_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)

    # Lifespan-initialized handles
    ops_engine: AsyncEngine | None = None
    ops_session_factory: async_sessionmaker[AsyncSession] | None = None
    langgraph_pool: AsyncConnectionPool[Any] | None = None
    thread_lock: ThreadLock | None = None
    observability: ObservabilityManager | None = None
    model_router: ModelRouter | None = None
    retrieval_client: RetrievalClient | None = None
    mcp_client: McpClient | None = None
    checkpointer: Any | None = None
    graph: Any | None = None
    _drain_watcher: asyncio.Task[None] | None = None

    # Resource ownership flags (prevent closing caller-injected test fixtures)
    _owns_router: bool = False
    _owns_retrieval: bool = False
    _owns_mcp: bool = False
    _owns_lock: bool = False

    async def startup(
        self,
        *,
        model_router: ModelRouter | None = None,
        thread_lock: ThreadLock | None = None,
        retrieval_client: RetrievalClient | None = None,
        mcp_client: McpClient | None = None,
        checkpointer: Any | None = None,
        extra_tools: Sequence[Any] | None = None,
        open_db_pool: bool = True,
        open_redis: bool = True,
    ) -> None:
        """런타임 리소스를 in-place 초기화한다. 모든 핸들은 첫 `await` 직전에 바인딩해 부분 기동 누수를 차단한다."""
        configure_logging(
            self.settings.service_name,
            self.settings.log_level,
            log_format=self.settings.log_format,
            app_env=self.settings.app_env,
        )
        validate_auth_settings(self.settings)

        self.observability = ObservabilityManager(self.settings)

        self._owns_router = model_router is None
        self.model_router = model_router or ModelRouter(self.settings)

        self._owns_retrieval = retrieval_client is None
        self.retrieval_client = retrieval_client or RetrievalClient(
            base_url=self.settings.retrieval_service_url,
            internal_api_token=self.settings.internal_api_token,
            connect_timeout_sec=self.settings.retrieval_connect_timeout_sec,
            read_timeout_sec=self.settings.retrieval_read_timeout_sec,
            sync_status_read_timeout_sec=self.settings.retrieval_sync_status_read_timeout_sec,
        )

        self._owns_mcp = mcp_client is None
        self.mcp_client = mcp_client or McpClient(
            server_url=self.settings.mcp_server_url,
            api_token=self.settings.mcp_api_token,
            enabled=self.settings.mcp_enabled,
            connect_timeout_sec=self.settings.mcp_connect_timeout_sec,
            read_timeout_sec=self.settings.mcp_read_timeout_sec,
            write_timeout_sec=self.settings.mcp_write_timeout_sec,
            pool_timeout_sec=self.settings.mcp_pool_timeout_sec,
            retry_cooldown_sec=self.settings.mcp_retry_cooldown_sec,
            empty_tools_retry_sec=self.settings.mcp_empty_tools_retry_sec,
        )

        self._owns_lock = thread_lock is None

        if open_db_pool:
            self.ops_engine = create_async_pg_engine(
                self.settings.ops_db_dsn,
                pool_size=self.settings.ops_db_pool_size,
                max_overflow=self.settings.ops_db_max_overflow,
            )
            self.ops_session_factory = create_session_factory(self.ops_engine)
            await probe_engine_startup(self.ops_engine, timeout_sec=5.0)

            self.langgraph_pool = create_langgraph_pool(
                self.settings.ops_db_dsn,
                max_size=self.settings.langgraph_pool_max_size,
            )
            await self.langgraph_pool.open(wait=True)

        if thread_lock is not None:
            self.thread_lock = thread_lock
        elif open_redis:
            self.thread_lock = RedisThreadLock(
                self.settings.redis_lock_url,
                ttl_ms=self.settings.lock_ttl_ms,
            )
        else:
            self.thread_lock = InMemoryThreadLock(ttl_ms=self.settings.lock_ttl_ms)

        if checkpointer is not None:
            self.checkpointer = checkpointer
        elif self.langgraph_pool is not None:
            self.checkpointer = AsyncPostgresSaver(self.langgraph_pool)
        else:
            self.checkpointer = MemorySaver()

        if self.mcp_client.enabled:
            await self.mcp_client.load_tools()

        self.graph = build_ops_graph(
            self.model_router,
            retrieval_client=self.retrieval_client,
            mcp_client=self.mcp_client,
            extra_tools=extra_tools,
            metrics=self.metrics,
            checkpointer=self.checkpointer,
        )

        # 기동 중 조기 SIGTERM으로 이미 is_draining=True가 설정됐다면 즉시 drain_event를 반영한다.
        if self.is_draining:
            self.drain_event.set()

        async def _watch_drain() -> None:
            await self.drain_event.wait()
            await asyncio.sleep(self.settings.sse_drain_timeout_sec)
            self.sse_cancel_event.set()

        self._drain_watcher = asyncio.create_task(_watch_drain(), name="ops-drain-watcher")

    def begin_drain(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """SIGTERM 수신 시 `/ready` 503 전환 및 드레인 타이머 기동을 스레드 안전하게 전파한다."""
        self.is_draining = True
        if loop is None:
            self.drain_event.set()
            return
        if not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self.drain_event.set)

    async def aclose(self) -> None:
        """90초 종료 예산(73s < 90s) 내에서 드레인 워처·Langfuse·소유 리소스를 정리한다."""
        if self._drain_watcher is not None:
            self._drain_watcher.cancel()
            with suppress(asyncio.CancelledError):
                await self._drain_watcher
            self._drain_watcher = None

        if self.observability is not None:
            await run_bounded_obs_shutdown(
                self.observability,
                timeout_sec=OBS_SHUTDOWN_TIMEOUT_SEC,
            )

        async def _close_resources() -> None:
            if self._owns_mcp and self.mcp_client is not None:
                with suppress(Exception):
                    await self.mcp_client.aclose()
            if self._owns_retrieval and self.retrieval_client is not None:
                with suppress(Exception):
                    await self.retrieval_client.aclose()
            if self._owns_router and self.model_router is not None:
                with suppress(Exception):
                    await self.model_router.aclose()
            if self._owns_lock and self.thread_lock is not None:
                with suppress(Exception):
                    await self.thread_lock.aclose()

            db_teardowns: list[Any] = []
            if self.langgraph_pool is not None:
                db_teardowns.append(self.langgraph_pool.close())
            if self.ops_engine is not None:
                db_teardowns.append(self.ops_engine.dispose())
            if db_teardowns:
                await asyncio.gather(*db_teardowns, return_exceptions=True)

        with suppress(TimeoutError):
            await asyncio.wait_for(_close_resources(), timeout=5.0)

        self.ops_engine = None
        self.ops_session_factory = None
        self.langgraph_pool = None
        self.thread_lock = None
        self.observability = None
        self.model_router = None
        self.retrieval_client = None
        self.mcp_client = None
        self.checkpointer = None
        self.graph = None
        self._owns_router = False
        self._owns_retrieval = False
        self._owns_mcp = False
        self._owns_lock = False

    def require_thread_lock(self) -> ThreadLock:
        if self.thread_lock is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Thread lock is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.thread_lock

    def require_graph(self) -> Any:
        if self.graph is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Ops agent graph is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.graph

    def require_observability(self) -> ObservabilityManager:
        if self.observability is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Observability manager is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.observability

    def require_ops_session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self.ops_session_factory is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Ops database engine is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.ops_session_factory
