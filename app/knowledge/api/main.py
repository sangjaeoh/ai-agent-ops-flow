from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.knowledge.api.core.errors import register_error_handlers
from app.knowledge.api.core.runtime import RetrievalRuntime
from app.knowledge.api.search.router import router as search_router
from app.knowledge.api.search.service import HybridRetriever
from app.knowledge.api.sync.router import router as sync_router
from app.knowledge.api.system.router import router as system_router
from app.knowledge.common.config import RetrievalSettings, get_retrieval_settings
from app.knowledge.common.ml_client import EmbeddingsProtocol, RerankerProtocol
from app.shared.http.middleware import SecurityHeadersMiddleware, TraceIdMiddleware
from app.shared.runtime.logging import configure_logging
from app.shared.runtime.version import APP_VERSION


def create_retrieval_app(
    *,
    settings: RetrievalSettings | None = None,
    embeddings: EmbeddingsProtocol | None = None,
    reranker: RerankerProtocol | None = None,
    retriever: HybridRetriever | None = None,
    open_db_pool: bool = True,
) -> FastAPI:
    app_settings = settings or get_retrieval_settings()
    runtime = RetrievalRuntime(settings=app_settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            await runtime.startup(
                embeddings=embeddings,
                reranker=reranker,
                retriever=retriever,
                open_db_pool=open_db_pool,
            )
            yield
        finally:
            await runtime.aclose()

    application = FastAPI(
        title="ai-agent-ops-flow retrieval-service",
        version=APP_VERSION,
        lifespan=lifespan,
    )
    application.state.runtime = runtime
    application.dependency_overrides[get_retrieval_settings] = lambda: runtime.settings

    register_error_handlers(application)
    application.add_middleware(SecurityHeadersMiddleware, csp_policy=None)
    application.add_middleware(TraceIdMiddleware)

    application.include_router(system_router)
    application.include_router(search_router)
    application.include_router(sync_router)
    return application


def main() -> None:
    import uvicorn

    settings = get_retrieval_settings()
    configure_logging(
        settings.service_name,
        settings.log_level,
        log_format=settings.log_format,
        app_env=settings.app_env,
    )
    application = create_retrieval_app(settings=settings)
    uvicorn.run(
        application,
        host="0.0.0.0",
        port=8002,
        log_config=None,
        timeout_graceful_shutdown=16,
    )


if __name__ == "__main__":
    main()
