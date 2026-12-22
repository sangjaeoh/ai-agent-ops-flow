from __future__ import annotations

import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request, status
from fastapi.responses import JSONResponse
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import BaseModel

from app.knowledge.api.retriever import (
    HybridRetriever,
    PostgresHybridRetriever,
)
from app.knowledge.api.sync_status import get_knowledge_sync_status
from app.knowledge.common.config import (
    RetrievalSettings,
    get_retrieval_settings,
    validate_retrieval_settings,
)
from app.knowledge.common.ml_client import (
    EmbeddingsProtocol,
    LiteLLMEmbeddings,
    LiteLLMReranker,
    MLServiceUnavailableError,
    RerankerProtocol,
)
from app.shared.contracts.enums import SearchMode
from app.shared.contracts.retrieval import (
    KnowledgeSyncStatusResponse,
    SearchItem,
    SearchRequest,
    SearchResponse,
)
from app.shared.db.pool import check_db_health, create_knowledge_pool
from app.shared.http.errors import ApiError, register_common_error_handlers
from app.shared.http.middleware import SecurityHeadersMiddleware, TraceIdMiddleware
from app.shared.runtime.logging import configure_logging
from app.shared.runtime.version import APP_VERSION

logger = logging.getLogger(__name__)


class RetrievalHealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "retrieval-service"


class RetrievalReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    knowledge_db: Literal["ok", "error"]


@dataclass(slots=True)
class RetrievalRuntime:
    """`retrieval-service` 프로세스의 DB 풀·임베딩·리랭커·검색기 수명주기 컨테이너."""

    settings: RetrievalSettings
    knowledge_pool: AsyncConnectionPool[Any] | None = None
    embeddings: EmbeddingsProtocol | None = None
    reranker: RerankerProtocol | None = None
    retriever: HybridRetriever | None = None
    owns_embeddings: bool = False
    owns_reranker: bool = False

    async def startup(
        self,
        *,
        embeddings: EmbeddingsProtocol | None = None,
        reranker: RerankerProtocol | None = None,
        retriever: HybridRetriever | None = None,
        open_db_pool: bool = True,
    ) -> None:
        configure_logging(
            self.settings.service_name,
            self.settings.log_level,
            log_format=self.settings.log_format,
            app_env=self.settings.app_env,
        )
        validate_retrieval_settings(self.settings)

        self.owns_embeddings = embeddings is None and retriever is None
        self.owns_reranker = reranker is None and retriever is None
        self.embeddings = embeddings
        self.reranker = reranker

        if open_db_pool:
            self.knowledge_pool = create_knowledge_pool(
                self.settings.knowledge_db_dsn,
                min_size=1,
                max_size=self.settings.knowledge_pool_max_size,
            )
            await self.knowledge_pool.open(wait=True)

        if retriever is not None:
            self.retriever = retriever
            return

        if self.embeddings is None:
            self.embeddings = LiteLLMEmbeddings(
                base_url=self.settings.litellm_ml_base_url,
                api_key=self.settings.litellm_master_key,
                model=self.settings.embed_alias,
                connect_timeout_sec=self.settings.ml_connect_timeout_sec,
                query_timeout_sec=self.settings.embed_query_timeout_sec,
                batch_timeout_sec=self.settings.embed_batch_timeout_sec,
            )
        if self.reranker is None:
            self.reranker = LiteLLMReranker(
                base_url=self.settings.litellm_ml_base_url,
                api_key=self.settings.litellm_master_key,
                model=self.settings.rerank_alias,
                connect_timeout_sec=self.settings.ml_connect_timeout_sec,
                read_timeout_sec=self.settings.rerank_read_timeout_sec,
            )
        if self.knowledge_pool is not None:
            self.retriever = PostgresHybridRetriever(
                pool=self.knowledge_pool,
                embeddings=self.embeddings,
                reranker=self.reranker,
                rerank_top_k=self.settings.rerank_top_k,
                rerank_score_threshold=self.settings.rerank_score_threshold,
                vector_score_threshold=self.settings.vector_score_threshold,
                rrf_k=self.settings.rrf_k,
                channel_limit=self.settings.channel_limit,
                search_timeout_sec=self.settings.search_timeout_sec,
                rerank_min_remaining_sec=self.settings.rerank_min_remaining_sec,
                db_statement_timeout_ms=self.settings.db_statement_timeout_ms,
            )

    async def aclose(self) -> None:
        if self.owns_embeddings and isinstance(self.embeddings, LiteLLMEmbeddings):
            with suppress(Exception):
                await self.embeddings.aclose()
        if self.owns_reranker and isinstance(self.reranker, LiteLLMReranker):
            with suppress(Exception):
                await self.reranker.aclose()
        if self.knowledge_pool is not None:
            with suppress(Exception):
                await self.knowledge_pool.close()
        self.knowledge_pool = None
        self.embeddings = None
        self.reranker = None
        self.retriever = None
        self.owns_embeddings = False
        self.owns_reranker = False

    def require_knowledge_pool(self) -> AsyncConnectionPool[Any]:
        if self.knowledge_pool is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Knowledge database pool is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.knowledge_pool

    def require_retriever(self) -> HybridRetriever:
        if self.retriever is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Hybrid retriever is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.retriever


def _require_internal_token(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    *,
    settings: Annotated[RetrievalSettings, Depends(get_retrieval_settings)],
) -> None:
    expected = settings.internal_api_token.strip()
    if not expected or not authorization:
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="Missing or invalid Bearer token.",
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(token.strip(), expected):
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="Missing or invalid Bearer token.",
        )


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

    @application.post(
        "/v1/search",
        response_model=SearchResponse,
        dependencies=[Depends(_require_internal_token)],
        tags=["search"],
    )
    async def search_knowledge(payload: SearchRequest) -> SearchResponse:
        if not runtime.settings.allow_eval_search_mode and payload.mode != SearchMode.HYBRID_RERANK:
            raise ApiError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="forbidden",
                detail=(
                    f"Search mode '{payload.mode}' is disabled when ALLOW_EVAL_SEARCH_MODE=false. Use 'hybrid_rerank'."
                ),
            )

        retriever_instance = runtime.require_retriever()
        result = await retriever_instance.search(payload.query, top_k=payload.top_k, mode=payload.mode)
        return SearchResponse(
            query=result.query,
            mode=result.mode,
            abstained=result.abstained,
            signal=result.signal,
            items=[SearchItem.model_validate(item) for item in result.items],
        )

    @application.get(
        "/v1/sync-status",
        response_model=KnowledgeSyncStatusResponse,
        dependencies=[Depends(_require_internal_token)],
        tags=["sync"],
    )
    async def sync_status(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> KnowledgeSyncStatusResponse:
        pool = runtime.require_knowledge_pool()
        return await get_knowledge_sync_status(pool, limit=limit)

    @application.get("/health", response_model=RetrievalHealthResponse, tags=["system"])
    async def health() -> RetrievalHealthResponse:
        return RetrievalHealthResponse(status="ok", service=runtime.settings.service_name)

    @application.get("/ready", response_model=RetrievalReadyResponse, tags=["system"])
    async def ready() -> RetrievalReadyResponse | JSONResponse:
        db_ok = await check_db_health(runtime.knowledge_pool)
        if not db_ok:
            payload = RetrievalReadyResponse(status="not_ready", knowledge_db="error")
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=payload.model_dump(),
                headers={"Retry-After": "5"},
            )
        return RetrievalReadyResponse(status="ready", knowledge_db="ok")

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
