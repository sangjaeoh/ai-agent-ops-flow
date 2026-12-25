from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from shared.contracts.events import KnowledgeSyncEvent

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

# outbox-publisher와 index-worker가 같은 토폴로지 값을 공유해야 기존 큐 선언 시 PRECONDITION_FAILED가 나지 않는다.
UPSERT_RETRY_TTL_MS = 30_000
DELETE_RETRY_TTL_MS = 10_000
DEFAULT_MAX_RETRIES = 4
DELIVERY_LIMIT = 5


@dataclass(frozen=True)
class DeliveryContext:
    queue_name: str
    retry_count: int
    max_retries: int = DEFAULT_MAX_RETRIES

    @property
    def will_dead_letter(self) -> bool:
        return self.retry_count >= self.max_retries


class ConsumerError(Exception):
    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        self.message = message
        super().__init__(f"[{error_code}] {message}")


class RetryableConsumerError(ConsumerError):
    """재시도 큐로 보낼 일시 장애 예외. 재시도 한도를 넘기면 DLQ로 이동한다."""


class NonRetryableConsumerError(ConsumerError):
    """재시도 없이 즉시 DLQ로 보낼 예외."""


class RequeueMessageError(Exception):
    """종료 중 메시지를 nack(requeue=True)로 되돌릴 때 쓰는 제어 예외."""


EventHandler = Callable[[KnowledgeSyncEvent, DeliveryContext], Awaitable[None]]


@runtime_checkable
class EventPublisher(Protocol):
    async def connect(self) -> None: ...

    async def publish(self, event: KnowledgeSyncEvent) -> None: ...

    async def close(self) -> None: ...


@runtime_checkable
class EventConsumer(Protocol):
    async def start(
        self,
        queue_name: str,
        handler: EventHandler,
        *,
        prefetch_count: int,
    ) -> None: ...

    async def stop(self) -> None: ...
