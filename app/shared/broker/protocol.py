from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from app.shared.contracts.events import KnowledgeSyncEvent

EXCHANGE_KNOWLEDGE_EVENTS = "ops.knowledge.events"
QUEUE_UPSERT = "rag.index.upsert"
QUEUE_UPSERT_RETRY = "rag.index.upsert.retry"
QUEUE_DELETE = "rag.index.delete"
QUEUE_DELETE_RETRY = "rag.index.delete.retry"
QUEUE_DLQ = "rag.index.dlq"

ALL_KNOWLEDGE_QUEUES: tuple[str, ...] = (
    QUEUE_UPSERT,
    QUEUE_UPSERT_RETRY,
    QUEUE_DELETE,
    QUEUE_DELETE_RETRY,
    QUEUE_DLQ,
)

# Shared RabbitMQ topology & retry defaults (used identically by outbox-relay and rag-worker
# so declare_knowledge_topology() never triggers PRECONDITION_FAILED on existing queues)
UPSERT_RETRY_TTL_MS = 30_000
DELETE_RETRY_TTL_MS = 10_000
DEFAULT_MAX_RETRIES = 4
DELIVERY_LIMIT = 5


@dataclass(frozen=True)
class DeliveryContext:
    """EventConsumer 핸들러에 전달하는 재시도 메타데이터."""

    queue_name: str
    retry_count: int
    max_retries: int = DEFAULT_MAX_RETRIES

    @property
    def will_dead_letter(self) -> bool:
        return self.retry_count >= self.max_retries


class ConsumerError(Exception):
    """EventConsumer 핸들러가 재시도·DLQ 라우팅을 지시할 때 사용하는 기본 예외."""

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        self.message = message
        super().__init__(f"[{error_code}] {message}")


class RetryableConsumerError(ConsumerError):
    """일시 장애 예외. 고정 TTL 재시도 큐로 보내며 횟수 초과 시 DLQ로 이동한다."""


class NonRetryableConsumerError(ConsumerError):
    """복구 불가능한 예외. 즉시 DLQ로 보낸다."""


class RequeueMessageError(Exception):
    """종료 시 브로커에 즉시 nack(requeue=True)을 요청하는 제어용 예외."""


EventHandler = Callable[[KnowledgeSyncEvent, DeliveryContext], Awaitable[None]]


@runtime_checkable
class EventPublisher(Protocol):
    """브로커 구현과 분리된 도메인 이벤트 발행 인터페이스."""

    async def connect(self) -> None: ...

    async def publish(self, event: KnowledgeSyncEvent) -> None: ...

    async def close(self) -> None: ...


@runtime_checkable
class EventConsumer(Protocol):
    """브로커 구현과 분리된 도메인 이벤트 구독 인터페이스."""

    async def start(
        self,
        queue_name: str,
        handler: EventHandler,
        *,
        prefetch_count: int,
    ) -> None: ...

    async def stop(self) -> None: ...
