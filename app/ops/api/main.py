from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from app.ops.api.chat.router import router as chat_router
from app.ops.api.core.errors import register_error_handlers
from app.ops.api.core.metrics import (
    SSE_STREAM_ROUTE_PATHS,
    MetricsRegistry,
    normalize_route_path,
)
from app.ops.api.core.runtime import OpsRuntime
from app.ops.api.directory.router import router as directory_router
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.infra.locks import ThreadLock
from app.ops.api.infra.mcp_client import McpClient
from app.ops.api.infra.retrieval_client import RetrievalClient
from app.ops.api.policies.router import router as policies_router
from app.ops.api.posts.router import router as posts_router
from app.ops.api.rag.router import router as rag_router
from app.ops.api.system.router import router as system_router
from app.ops.common.config import OpsSettings, get_ops_settings
from app.shared.http.middleware import SecurityHeadersMiddleware, TraceIdMiddleware
from app.shared.runtime.version import APP_VERSION

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
STATIC_INDEX_PATH = STATIC_DIR / "index.html"


def create_app(
    *,
    settings: OpsSettings | None = None,
    model_router: ModelRouter | None = None,
    thread_lock: ThreadLock | None = None,
    retrieval_client: RetrievalClient | None = None,
    mcp_client: McpClient | None = None,
    checkpointer: Any | None = None,
    extra_tools: Sequence[Any] | None = None,
    open_db_pool: bool = True,
    open_redis: bool = True,
) -> FastAPI:
    app_settings = settings or get_ops_settings()
    metrics_registry = MetricsRegistry()
    runtime = OpsRuntime(settings=app_settings, metrics=metrics_registry)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            await runtime.startup(
                model_router=model_router,
                thread_lock=thread_lock,
                retrieval_client=retrieval_client,
                mcp_client=mcp_client,
                checkpointer=checkpointer,
                extra_tools=extra_tools,
                open_db_pool=open_db_pool,
                open_redis=open_redis,
            )
            yield
        finally:
            await runtime.aclose()

    def _on_request_complete(
        scope: Scope,
        status_code: int,
        duration_sec: float,
        content_type: str,
    ) -> None:
        method = str(scope.get("method", "UNKNOWN"))
        route_path = normalize_route_path(scope)
        if route_path == "/metrics":
            return

        metrics_registry.http_requests_total.labels(
            method=method,
            path=route_path,
            status=str(status_code),
        ).inc()

        if route_path in SSE_STREAM_ROUTE_PATHS:
            if "text/event-stream" in content_type.lower():
                metrics_registry.sse_stream_duration_seconds.labels(path=route_path).observe(duration_sec)
            return

        metrics_registry.http_request_duration_seconds.labels(
            method=method,
            path=route_path,
        ).observe(duration_sec)

    application = FastAPI(
        title="ai-agent-ops-flow",
        version=APP_VERSION,
        lifespan=lifespan,
    )
    application.state.runtime = runtime
    application.dependency_overrides[get_ops_settings] = lambda: runtime.settings

    register_error_handlers(application)
    application.add_middleware(SecurityHeadersMiddleware, vary_header="X-User-Id")
    application.add_middleware(TraceIdMiddleware, on_request_complete=_on_request_complete)
    application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    application.include_router(system_router)
    application.include_router(directory_router)
    application.include_router(chat_router)
    application.include_router(posts_router)
    application.include_router(policies_router)
    application.include_router(rag_router)

    @application.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_INDEX_PATH, media_type="text/html; charset=utf-8")

    return application
