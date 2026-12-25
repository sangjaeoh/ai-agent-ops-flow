from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.knowledge.api.search.service import HybridRetriever, PostgresHybridRetriever
from app.knowledge.common.config import RetrievalSettings, validate_retrieval_settings
from app.knowledge.common.ml_client import (
    EmbeddingsProtocol,
    LiteLLMEmbeddings,
    LiteLLMReranker,
    RerankerProtocol,
)
from app.shared.db.sqlalchemy import (
    create_async_pg_engine,
    create_session_factory,
    probe_engine_startup,
)
from app.shared.http.errors import ApiError
from app.shared.runtime.logging import configure_logging


@dataclass(slots=True)
class RetrievalRuntime:
    settings: RetrievalSettings
    knowledge_engine: AsyncEngine | None = None
    knowledge_session_factory: async_sessionmaker[AsyncSession] | None = None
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
            # WHY: 단일 연결 순차 실행(요청당 1커넥션) 구조이므로 max_overflow=0으로 불필요한 overflow 연결 생성·파기를 막는다.
            self.knowledge_engine = create_async_pg_engine(
                self.settings.knowledge_db_dsn,
                pool_size=self.settings.knowledge_pool_max_size,
                max_overflow=0,
            )
            self.knowledge_session_factory = create_session_factory(self.knowledge_engine)
            await probe_engine_startup(self.knowledge_engine, timeout_sec=5.0)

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
        if self.knowledge_session_factory is not None:
            self.retriever = PostgresHybridRetriever(
                session_factory=self.knowledge_session_factory,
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
        if self.knowledge_engine is not None:
            with suppress(Exception):
                await self.knowledge_engine.dispose()
        self.knowledge_engine = None
        self.knowledge_session_factory = None
        self.embeddings = None
        self.reranker = None
        self.retriever = None
        self.owns_embeddings = False
        self.owns_reranker = False

    def require_knowledge_session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self.knowledge_session_factory is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Knowledge database engine is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.knowledge_session_factory

    def require_retriever(self) -> HybridRetriever:
        if self.retriever is None:
            raise ApiError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="service_unavailable",
                detail="Hybrid retriever is not initialized.",
                headers={"Retry-After": "5"},
            )
        return self.retriever
