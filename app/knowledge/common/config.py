from __future__ import annotations

import math
from functools import lru_cache

from app.knowledge.common.ml_client import (
    DEFAULT_EMBED_ALIAS,
    DEFAULT_EMBED_BATCH_SIZE,
    DEFAULT_RERANK_ALIAS,
)
from app.shared.broker.protocol import DEFAULT_MAX_RETRIES
from app.shared.runtime.config import (
    BaseServiceSettings,
    validate_http_url,
    validate_production_dsn,
    validate_production_secret,
)

_PG_SCHEMES = ("postgresql", "postgres", "postgresql+psycopg")
_AMQP_SCHEMES = ("amqp", "amqps")


def _validate_positive_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0.0:
        raise RuntimeError(f"{name} must be a positive finite number.")


class BaseKnowledgeSettings(BaseServiceSettings):
    """`rag-worker`와 `retrieval-service`가 공유하는 Knowledge DB·LiteLLM ML 설정."""

    # PostgreSQL (knowledge_rw 권한)
    knowledge_db_dsn: str = "postgresql://knowledge_rw:knowledge_rw_pass@postgres:5432/ops_flow"

    # LiteLLM Proxy ML 엔드포인트 (/v1 접미사 제외) 및 ML 타임아웃
    litellm_ml_base_url: str = "http://litellm:4000"
    litellm_master_key: str = "dev-litellm-master-key"
    embed_alias: str = DEFAULT_EMBED_ALIAS
    ml_connect_timeout_sec: float = 2.0
    embed_query_timeout_sec: float = 4.0
    embed_batch_timeout_sec: float = 30.0

    def validate_common_startup(self) -> None:
        validate_http_url("LITELLM_ML_BASE_URL", self.litellm_ml_base_url)
        _validate_positive_finite("ML_CONNECT_TIMEOUT_SEC", self.ml_connect_timeout_sec)
        _validate_positive_finite("EMBED_QUERY_TIMEOUT_SEC", self.embed_query_timeout_sec)
        _validate_positive_finite("EMBED_BATCH_TIMEOUT_SEC", self.embed_batch_timeout_sec)

    def validate_production_startup(self) -> None:
        validate_production_secret("LITELLM_MASTER_KEY", self.litellm_master_key)
        validate_production_dsn("KNOWLEDGE_DB_DSN", self.knowledge_db_dsn, allowed_schemes=_PG_SCHEMES)


class KnowledgeWorkerSettings(BaseKnowledgeSettings):
    """`rag-worker` 인덱싱 데몬 전용 환경 설정."""

    service_name: str = "rag-worker"

    # PostgreSQL (knowledge_rw 권한) 풀 크기
    knowledge_db_pool_size: int = 2
    knowledge_db_max_overflow: int = 2

    # 청킹 및 임베딩 마이크로 배치 한도
    embed_max_concurrency: int = 1
    embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE
    max_chunk_chars: int = 500
    chunk_overlap: int = 80

    # RabbitMQ 브로커, 컨슈머 재시도/드레인, 하트비트 경로
    rabbitmq_url: str = "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow"
    heartbeat_path: str = "/tmp/worker.heartbeat"
    worker_drain_timeout_sec: float = 33.0
    broker_max_retries: int = DEFAULT_MAX_RETRIES

    def validate_common_startup(self) -> None:
        super().validate_common_startup()
        if self.knowledge_db_pool_size < 1:
            raise RuntimeError("KNOWLEDGE_DB_POOL_SIZE must be at least 1.")
        if self.knowledge_db_max_overflow < 0:
            raise RuntimeError("KNOWLEDGE_DB_MAX_OVERFLOW must be non-negative.")
        if self.max_chunk_chars < 1:
            raise RuntimeError("MAX_CHUNK_CHARS must be at least 1.")
        if not (0 <= self.chunk_overlap < self.max_chunk_chars):
            raise RuntimeError("CHUNK_OVERLAP must satisfy 0 <= CHUNK_OVERLAP < MAX_CHUNK_CHARS.")
        if not (1 <= self.embed_batch_size <= 32):
            raise RuntimeError("EMBED_BATCH_SIZE must be between 1 and 32.")
        if self.embed_max_concurrency < 1:
            raise RuntimeError("EMBED_MAX_CONCURRENCY must be at least 1.")
        _validate_positive_finite("WORKER_DRAIN_TIMEOUT_SEC", self.worker_drain_timeout_sec)
        if self.broker_max_retries < 0:
            raise RuntimeError("BROKER_MAX_RETRIES must be non-negative.")

    def validate_production_startup(self) -> None:
        super().validate_production_startup()
        validate_production_dsn("RABBITMQ_URL", self.rabbitmq_url, allowed_schemes=_AMQP_SCHEMES)


class RetrievalSettings(BaseKnowledgeSettings):
    """`retrieval-service` 내부 검색·동기화 API 전용 환경 설정."""

    service_name: str = "retrieval-service"

    # PostgreSQL (knowledge_rw 권한) 풀 최대 크기
    knowledge_pool_max_size: int = 6

    rerank_alias: str = DEFAULT_RERANK_ALIAS

    # 3채널 하이브리드 RRF, 리랭크, 검색/DB 타임아웃 파라미터
    vector_score_threshold: float = 0.35
    rrf_k: int = 60
    channel_limit: int = 20
    rerank_top_k: int = 12
    rerank_score_threshold: float = 0.35
    rerank_read_timeout_sec: float = 8.0
    search_timeout_sec: float = 14.5
    rerank_min_remaining_sec: float = 1.0
    db_statement_timeout_ms: int = 3000

    # 내부 Bearer 인증 및 평가용 검색 모드 제어 (운영 안전을 위해 기본값은 False)
    internal_api_token: str = "dev-internal-token"  # noqa: S105  # local dev fallback; validated in production
    allow_eval_search_mode: bool = False

    def validate_common_startup(self) -> None:
        super().validate_common_startup()
        if self.knowledge_pool_max_size < 1:
            raise RuntimeError("KNOWLEDGE_POOL_MAX_SIZE must be at least 1.")
        if self.rrf_k < 1:
            raise RuntimeError("RRF_K must be at least 1.")
        if self.channel_limit < 1:
            raise RuntimeError("CHANNEL_LIMIT must be at least 1.")
        if not (1 <= self.rerank_top_k <= 24):
            raise RuntimeError("RERANK_TOP_K must be between 1 and 24.")
        if not (0.0 <= self.vector_score_threshold <= 1.0):
            raise RuntimeError("VECTOR_SCORE_THRESHOLD must be within [0.0, 1.0].")
        if not (0.0 <= self.rerank_score_threshold <= 1.0):
            raise RuntimeError("RERANK_SCORE_THRESHOLD must be within [0.0, 1.0].")
        _validate_positive_finite("RERANK_READ_TIMEOUT_SEC", self.rerank_read_timeout_sec)
        _validate_positive_finite("SEARCH_TIMEOUT_SEC", self.search_timeout_sec)
        if not math.isfinite(self.rerank_min_remaining_sec) or self.rerank_min_remaining_sec < 0.0:
            raise RuntimeError("RERANK_MIN_REMAINING_SEC must be a non-negative finite number.")
        if self.db_statement_timeout_ms < 100:
            raise RuntimeError("DB_STATEMENT_TIMEOUT_MS must be at least 100.")

    def validate_production_startup(self) -> None:
        if self.allow_eval_search_mode:
            raise RuntimeError(
                "APP_ENV=production forbids ALLOW_EVAL_SEARCH_MODE=true. Disable evaluation search modes in production."
            )
        validate_production_secret("INTERNAL_API_TOKEN", self.internal_api_token)
        super().validate_production_startup()


def validate_worker_settings(settings: KnowledgeWorkerSettings) -> None:
    """기동 시 `rag-worker` 공통 경계와 운영 시크릿·DSN 설정을 Fail-Closed로 검증한다."""
    settings.validate_startup()


def validate_retrieval_settings(settings: RetrievalSettings) -> None:
    """기동 시 `retrieval-service` 공통 경계와 운영 평가 모드·시크릿·DSN 설정을 Fail-Closed로 검증한다."""
    settings.validate_startup()


@lru_cache(maxsize=1)
def get_knowledge_worker_settings() -> KnowledgeWorkerSettings:
    return KnowledgeWorkerSettings()


@lru_cache(maxsize=1)
def get_retrieval_settings() -> RetrievalSettings:
    return RetrievalSettings()
