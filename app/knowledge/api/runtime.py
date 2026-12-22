from __future__ import annotations

import hmac
from contextlib import suppress
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, Request, status
from psycopg_pool import AsyncConnectionPool

from app.knowledge.api.retriever import (
    HybridRetriever,
    PostgresHybridRetriever,
)
from app.knowledge.common.config import (
    RetrievalSettings,
    get_retrieval_settings,
    validate_retrieval_settings,
)
from app.knowledge.common.ml_client import (
    EmbeddingsProtocol,
    LiteLLMEmbeddings,
    LiteLLMReranker,
    RerankerProtocol,
)
from app.shared.db.pool import create_knowledge_pool
from app.shared.http.errors import ApiError
from app.shared.runtime.logging import configure_logging


@dataclass(slots=True)
class RetrievalRuntime:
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


def get_retrieval_runtime(request: Request) -> RetrievalRuntime:
    runtime = getattr(request.app.state, "runtime", None)
    if not isinstance(runtime, RetrievalRuntime):
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            detail="Retrieval runtime is not initialized.",
            headers={"Retry-After": "5"},
        )
    return runtime


RetrievalRuntimeDep = Annotated[RetrievalRuntime, Depends(get_retrieval_runtime)]


def require_internal_token(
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
