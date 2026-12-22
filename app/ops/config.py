from __future__ import annotations

from functools import lru_cache

from app.shared.config import (
    BaseServiceSettings,
    validate_production_dsn,
    validate_production_redis_url,
    validate_production_secret,
)

# 90초 종료 예산(stop_grace_period: 90s) 중 내부 고정 단계:
# Uvicorn SSE 버퍼(5s) + Langfuse 종료 상한(3s) + DB/리소스 정리 상한(5s) = 13s
_SHUTDOWN_FIXED_OVERHEAD_SEC = 5 + 3 + 5
_SHUTDOWN_TOTAL_BUDGET_CAP_SEC = 85


class OpsSettings(BaseServiceSettings):
    """무상태 `api` 서비스 전용 환경 설정."""

    service_name: str = "api"

    # PostgreSQL (ops_api_rw 권한)
    ops_db_dsn: str = "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow"
    ops_db_pool_size: int = 4
    ops_db_max_overflow: int = 2
    langgraph_pool_max_size: int = 8

    # Redis 분산 스레드 락 (로컬 Compose DB 0)
    redis_lock_url: str = "redis://redis:6379/0"

    # LiteLLM Proxy (OpenAI 호환 /v1 엔드포인트)
    litellm_llm_base_url: str = "http://litellm:4000/v1"
    litellm_master_key: str = "dev-litellm-master-key"
    llm_fast_alias: str = "ops-fast"
    llm_main_alias: str = "ops-main"
    llm_read_timeout_sec: float = 45.0

    # 내부 retrieval-service 클라이언트
    retrieval_service_url: str = "http://retrieval-service:8002"
    internal_api_token: str = "dev-internal-token"

    # 에이전트 가드레일, SSE keepalive, 락 TTL/하트비트, 90초 종료 예산(합계 83초 < 90초)
    max_iterations: int = 3
    compression_enabled: bool = True
    lock_ttl_ms: int = 30_000
    lock_heartbeat_interval_sec: float = 10.0
    lock_safety_margin_sec: float = 5.0
    sse_keepalive_interval_sec: float = 15.0
    lame_duck_timeout_sec: int = 5
    sse_drain_timeout_sec: int = 55
    bg_drain_timeout_sec: int = 10

    # FastMCP 클라이언트
    mcp_enabled: bool = False
    mcp_server_url: str = "http://mcp-server:8001/mcp"
    mcp_api_token: str = "dev-mcp-secret"

    # 경량 인증 및 관리자 쓰기 API 가드
    admin_api_key: str = "dev-admin-key"
    default_user_id: str = "EMP-001"

    # Langfuse v5 OTel 관측 (키 미설정 시 fail-open No-Op)
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"

    def validate_common_startup(self) -> None:
        if self.ops_db_pool_size < 1:
            raise RuntimeError("OPS_DB_POOL_SIZE must be at least 1.")
        if self.ops_db_max_overflow < 0:
            raise RuntimeError("OPS_DB_MAX_OVERFLOW must be non-negative.")
        if self.langgraph_pool_max_size < 1:
            raise RuntimeError("LANGGRAPH_POOL_MAX_SIZE must be at least 1.")
        if self.llm_read_timeout_sec <= 0:
            raise RuntimeError("LLM_READ_TIMEOUT_SEC must be positive.")
        if not (1 <= self.max_iterations <= 10):
            raise RuntimeError("MAX_ITERATIONS must be between 1 and 10.")
        if self.lock_ttl_ms <= 0:
            raise RuntimeError("LOCK_TTL_MS must be positive.")
        if self.lock_heartbeat_interval_sec <= 0:
            raise RuntimeError("LOCK_HEARTBEAT_INTERVAL_SEC must be positive.")
        if self.lock_safety_margin_sec < 0:
            raise RuntimeError("LOCK_SAFETY_MARGIN_SEC must be non-negative.")
        ttl_sec = self.lock_ttl_ms / 1000.0
        if ttl_sec <= (self.lock_heartbeat_interval_sec + self.lock_safety_margin_sec):
            raise RuntimeError(
                "LOCK_TTL_MS (in seconds) must be strictly greater than "
                "LOCK_HEARTBEAT_INTERVAL_SEC + LOCK_SAFETY_MARGIN_SEC."
            )
        if self.sse_keepalive_interval_sec <= 0:
            raise RuntimeError("SSE_KEEPALIVE_INTERVAL_SEC must be positive.")
        if self.lame_duck_timeout_sec < 0 or self.sse_drain_timeout_sec < 0 or self.bg_drain_timeout_sec < 0:
            raise RuntimeError("Shutdown timeout budgets must be non-negative integers.")
        total_shutdown_sec = (
            self.lame_duck_timeout_sec
            + self.sse_drain_timeout_sec
            + self.bg_drain_timeout_sec
            + _SHUTDOWN_FIXED_OVERHEAD_SEC
        )
        if total_shutdown_sec > _SHUTDOWN_TOTAL_BUDGET_CAP_SEC:
            raise RuntimeError(
                f"Total shutdown budget ({total_shutdown_sec}s) exceeds "
                f"{_SHUTDOWN_TOTAL_BUDGET_CAP_SEC}s cap within 90s stop_grace_period."
            )

    def validate_production_startup(self) -> None:
        if self.default_user_id.strip():
            raise RuntimeError(
                "APP_ENV=production forbids DEFAULT_USER_ID fallback. "
                "Clear DEFAULT_USER_ID or replace app.ops.auth.get_current_user with OIDC/JWT auth."
            )

        validate_production_secret("ADMIN_API_KEY", self.admin_api_key)
        validate_production_secret("INTERNAL_API_TOKEN", self.internal_api_token)
        if self.mcp_enabled:
            validate_production_secret("MCP_API_TOKEN", self.mcp_api_token)
        validate_production_secret("LITELLM_MASTER_KEY", self.litellm_master_key)
        validate_production_dsn(
            "OPS_DB_DSN",
            self.ops_db_dsn,
            allowed_schemes=("postgresql", "postgres", "postgresql+psycopg"),
        )
        validate_production_redis_url("REDIS_LOCK_URL", self.redis_lock_url)


@lru_cache(maxsize=1)
def get_ops_settings() -> OpsSettings:
    return OpsSettings()
