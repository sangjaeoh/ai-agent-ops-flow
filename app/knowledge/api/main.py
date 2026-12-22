from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from app.knowledge.api.retriever import HybridRetriever
from app.knowledge.api.router import router as retrieval_router
from app.knowledge.api.runtime import RetrievalRuntime
from app.knowledge.common.config import RetrievalSettings, get_retrieval_settings
from app.knowledge.common.ml_client import (
    EmbeddingsProtocol,
    MLServiceUnavailableError,
    RerankerProtocol,
)
from app.shared.http.errors import register_common_error_handlers
from app.shared.http.middleware import SecurityHeadersMiddleware, TraceIdMiddleware
from app.shared.runtime.logging import configure_logging
from app.shared.runtime.version import APP_VERSION

logger = logging.getLogger(__name__)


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

    register_common_error_handlers(application)
    application.add_middleware(SecurityHeadersMiddleware, csp_policy=None)
    application.add_middleware(TraceIdMiddleware)

    @application.exception_handler(MLServiceUnavailableError)
    async def handle_ml_unavailable(_request: Request, exc: MLServiceUnavailableError) -> JSONResponse:
        logger.warning("검색 처리 중 ML 서비스 이용 불가: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "ml_service_unavailable", "detail": str(exc)},
            headers={"Retry-After": "5"},
        )

    @application.exception_handler(PoolTimeout)
    async def handle_pool_timeout(_request: Request, _exc: PoolTimeout) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "db_pool_exhausted", "detail": "Knowledge DB connection pool is saturated."},
            headers={"Retry-After": "5"},
        )

    application.include_router(retrieval_router)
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
