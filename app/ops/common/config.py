from __future__ import annotations

import math
from functools import lru_cache

from app.shared.runtime.config import (
    BaseServiceSettings,
    validate_http_url,
    validate_production_dsn,
    validate_production_redis_url,
    validate_production_secret,
)

_PG_SCHEMES = ("postgresql", "postgres", "postgresql+psycopg")
_AMQP_SCHEMES = ("amqp", "amqps")

# 90초 종료 예산 중 고정 오버헤드: Uvicorn SSE 버퍼 5s + Langfuse 종료 3s + DB/리소스 정리 5s = 13s
_SHUTDOWN_FIXED_OVERHEAD_SEC = 5 + 3 + 5
_SHUTDOWN_TOTAL_BUDGET_CAP_SEC = 85


def _require_positive_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError(f"{name} must be a positive finite number.")


def _require_non_negative_finite(name: str, value: float) -> None:
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(f"{name} must be a non-negative finite number.")


class BaseOpsSettings(BaseServiceSettings):
    ops_db_dsn: str = "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow"

    def validate_production_startup(self) -> None:
        validate_production_dsn("OPS_DB_DSN", self.ops_db_dsn, allowed_schemes=_PG_SCHEMES)


class OpsSettings(BaseOpsSettings):
    service_name: str = "api"

    ops_db_pool_size: int = 4
    ops_db_max_overflow: int = 2
    langgraph_pool_max_size: int = 8

    redis_lock_url: str = "redis://redis:6379/0"

    # OpenAI 호환 /v1 엔드포인트
    litellm_llm_base_url: str = "http://litellm:4000/v1"
    litellm_master_key: str = "dev-litellm-master-key"
    llm_chat_alias: str = "ops-chat"
    llm_read_timeout_sec: float = 45.0

    retrieval_service_url: str = "http://retrieval-service:8002"
    internal_api_token: str = "dev-internal-token"  # noqa: S105 - local-dev default; rejected in production
    retrieval_connect_timeout_sec: float = 2.0
    retrieval_read_timeout_sec: float = 16.0
    retrieval_sync_status_read_timeout_sec: float = 5.0

    max_iterations: int = 3
    chat_history_window_turns: int = 8
    lock_ttl_ms: int = 120_000
    sse_keepalive_interval_sec: float = 15.0
    # 90초 stop_grace_period 예산 내에 맞추기 위한 종료 한도 (합계 73초)
    lame_duck_timeout_sec: int = 5
    sse_drain_timeout_sec: int = 55

    mcp_enabled: bool = False
    mcp_server_url: str = "http://mcp-server:8001/mcp"
    mcp_api_token: str = "dev-mcp-secret"  # noqa: S105 - local-dev default; rejected in production
    mcp_connect_timeout_sec: float = 2.0
    mcp_read_timeout_sec: float = 10.0
    mcp_write_timeout_sec: float = 10.0
    mcp_pool_timeout_sec: float = 5.0
    mcp_retry_cooldown_sec: float = 5.0
    mcp_empty_tools_retry_sec: float = 60.0

    admin_api_key: str = "dev-admin-key"
    default_user_id: str = "EMP-001"

    # 키 미설정 시 No-Op으로 동작한다.
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"

    def _validate_service_urls(self) -> None:
        validate_http_url("LITELLM_LLM_BASE_URL", self.litellm_llm_base_url)
        validate_http_url("RETRIEVAL_SERVICE_URL", self.retrieval_service_url)
        if self.mcp_enabled:
            validate_http_url("MCP_SERVER_URL", self.mcp_server_url)
        if self.langfuse_public_key.strip() or self.langfuse_secret_key.strip():
            validate_http_url("LANGFUSE_BASE_URL", self.langfuse_base_url)

    def _validate_client_timeouts(self) -> None:
        for env_name, val in (
            ("LLM_READ_TIMEOUT_SEC", self.llm_read_timeout_sec),
            ("RETRIEVAL_CONNECT_TIMEOUT_SEC", self.retrieval_connect_timeout_sec),
            ("RETRIEVAL_READ_TIMEOUT_SEC", self.retrieval_read_timeout_sec),
            ("RETRIEVAL_SYNC_STATUS_READ_TIMEOUT_SEC", self.retrieval_sync_status_read_timeout_sec),
            ("MCP_CONNECT_TIMEOUT_SEC", self.mcp_connect_timeout_sec),
            ("MCP_READ_TIMEOUT_SEC", self.mcp_read_timeout_sec),
            ("MCP_WRITE_TIMEOUT_SEC", self.mcp_write_timeout_sec),
            ("MCP_POOL_TIMEOUT_SEC", self.mcp_pool_timeout_sec),
            ("SSE_KEEPALIVE_INTERVAL_SEC", self.sse_keepalive_interval_sec),
        ):
            _require_positive_finite(env_name, val)

        for env_name, val in (
            ("MCP_RETRY_COOLDOWN_SEC", self.mcp_retry_cooldown_sec),
            ("MCP_EMPTY_TOOLS_RETRY_SEC", self.mcp_empty_tools_retry_sec),
        ):
            _require_non_negative_finite(env_name, val)

    def _validate_shutdown_budget(self) -> None:
        if self.lame_duck_timeout_sec < 0 or self.sse_drain_timeout_sec < 0:
            raise RuntimeError("Shutdown timeout budgets must be non-negative integers.")
        total_shutdown_sec = self.lame_duck_timeout_sec + self.sse_drain_timeout_sec + _SHUTDOWN_FIXED_OVERHEAD_SEC
        if total_shutdown_sec > _SHUTDOWN_TOTAL_BUDGET_CAP_SEC:
            raise RuntimeError(
                f"Total shutdown budget ({total_shutdown_sec}s) exceeds "
                f"{_SHUTDOWN_TOTAL_BUDGET_CAP_SEC}s cap within 90s stop_grace_period."
            )

    def validate_common_startup(self) -> None:
        if self.ops_db_pool_size < 1:
            raise RuntimeError("OPS_DB_POOL_SIZE must be at least 1.")
        if self.ops_db_max_overflow < 0:
            raise RuntimeError("OPS_DB_MAX_OVERFLOW must be non-negative.")
        if self.langgraph_pool_max_size < 1:
            raise RuntimeError("LANGGRAPH_POOL_MAX_SIZE must be at least 1.")
        if not (1 <= self.max_iterations <= 10):
            raise RuntimeError("MAX_ITERATIONS must be between 1 and 10.")
        if self.chat_history_window_turns < 1:
            raise RuntimeError("CHAT_HISTORY_WINDOW_TURNS must be at least 1.")
        if self.lock_ttl_ms <= 0:
            raise RuntimeError("LOCK_TTL_MS must be positive.")

        self._validate_service_urls()
        self._validate_client_timeouts()
        self._validate_shutdown_budget()

    def validate_production_startup(self) -> None:
        if self.default_user_id.strip():
            raise RuntimeError(
                "APP_ENV=production forbids DEFAULT_USER_ID fallback. "
                "Clear DEFAULT_USER_ID or replace app.ops.api.core.auth.get_current_user with OIDC/JWT auth."
            )

        validate_production_secret("ADMIN_API_KEY", self.admin_api_key)
        validate_production_secret("INTERNAL_API_TOKEN", self.internal_api_token)
        if self.mcp_enabled:
            validate_production_secret("MCP_API_TOKEN", self.mcp_api_token)
        validate_production_secret("LITELLM_MASTER_KEY", self.litellm_master_key)
        super().validate_production_startup()
        validate_production_redis_url("REDIS_LOCK_URL", self.redis_lock_url)


class RelaySettings(BaseOpsSettings):
    service_name: str = "outbox-relay"

    # ops_api_rw 권한, ops.domain_outbox 전용
    relay_db_pool_size: int = 1
    relay_db_max_overflow: int = 1

    rabbitmq_url: str = "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow"

    poll_interval_sec: float = 0.5
    batch_size: int = 20
    lease_timeout_sec: int = 60
    backoff_min_sec: float = 1.0
    backoff_max_sec: float = 15.0
    heartbeat_path: str = "/tmp/relay.heartbeat"

    def validate_common_startup(self) -> None:
        if self.relay_db_pool_size < 1:
            raise RuntimeError("RELAY_DB_POOL_SIZE must be at least 1.")
        if self.relay_db_max_overflow < 0:
            raise RuntimeError("RELAY_DB_MAX_OVERFLOW must be non-negative.")
        if self.poll_interval_sec <= 0:
            raise RuntimeError("POLL_INTERVAL_SEC must be positive.")
        if self.batch_size < 1:
            raise RuntimeError("BATCH_SIZE must be at least 1.")
        if self.lease_timeout_sec < 1:
            raise RuntimeError("LEASE_TIMEOUT_SEC must be at least 1.")
        if self.backoff_min_sec <= 0 or self.backoff_max_sec < self.backoff_min_sec:
            raise RuntimeError("BACKOFF_MIN_SEC must be positive and <= BACKOFF_MAX_SEC.")

    def validate_production_startup(self) -> None:
        super().validate_production_startup()
        validate_production_dsn("RABBITMQ_URL", self.rabbitmq_url, allowed_schemes=_AMQP_SCHEMES)


def validate_relay_settings(settings: RelaySettings) -> None:
    settings.validate_startup()


@lru_cache(maxsize=1)
def get_ops_settings() -> OpsSettings:
    return OpsSettings()


@lru_cache(maxsize=1)
def get_relay_settings() -> RelaySettings:
    return RelaySettings()
