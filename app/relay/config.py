from __future__ import annotations

from functools import lru_cache

from app.shared.runtime.config import BaseServiceSettings, validate_production_dsn

_PG_SCHEMES = ("postgresql", "postgres", "postgresql+psycopg")
_AMQP_SCHEMES = ("amqp", "amqps")


class RelaySettings(BaseServiceSettings):
    """`outbox-relay` 데몬 전용 환경 설정."""

    service_name: str = "outbox-relay"

    # PostgreSQL (ops_api_rw 권한, ops.domain_outbox 전용)
    ops_db_dsn: str = "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow"
    relay_db_pool_size: int = 1
    relay_db_max_overflow: int = 1

    # RabbitMQ 브로커 URL
    rabbitmq_url: str = "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow"

    # 폴링, 행 선점, 리스 복구, 백오프 경계 설정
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
        validate_production_dsn("OPS_DB_DSN", self.ops_db_dsn, allowed_schemes=_PG_SCHEMES)
        validate_production_dsn("RABBITMQ_URL", self.rabbitmq_url, allowed_schemes=_AMQP_SCHEMES)


def validate_relay_settings(settings: RelaySettings) -> None:
    """기동 시 `outbox-relay` 공통 경계와 운영 DSN·브로커 설정을 Fail-Closed로 검증한다."""
    settings.validate_startup()


@lru_cache(maxsize=1)
def get_relay_settings() -> RelaySettings:
    return RelaySettings()
