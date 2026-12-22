from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.shared.broker.protocol import (
    ALL_KNOWLEDGE_QUEUES,
    DEFAULT_MAX_RETRIES,
    DELETE_RETRY_TTL_MS,
    DELIVERY_LIMIT,
    EXCHANGE_KNOWLEDGE_EVENTS,
    QUEUE_DELETE,
    QUEUE_DELETE_RETRY,
    QUEUE_DLQ,
    QUEUE_UPSERT,
    QUEUE_UPSERT_RETRY,
    UPSERT_RETRY_TTL_MS,
    DeliveryContext,
    EventHandler,
    NonRetryableConsumerError,
    RequeueMessageError,
    RetryableConsumerError,
)
from app.shared.contracts.enums import SyncErrorCode
from app.shared.contracts.events import (
    ROUTING_KEY_DELETE,
    ROUTING_KEY_UPSERT,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.runtime.logging import trace_id_var

logger = logging.getLogger(__name__)

_RETRY_QUEUE_MAP: dict[str, str] = {
    QUEUE_UPSERT: QUEUE_UPSERT_RETRY,
    QUEUE_DELETE: QUEUE_DELETE_RETRY,
}


def _load_aio_pika() -> Any:
    """`api` 프로세스 `sys.modules` 오염을 막기 위해 `aio_pika`를 지연 임포트한다."""
    import aio_pika

    return aio_pika


def _decode_header_str(raw: Any, default: str = "") -> str:
    if raw is None:
        return default
    if isinstance(raw, (bytes, bytearray)):
        decoded = raw.decode("utf-8", errors="replace").strip()
        return decoded or default
    text = str(raw).strip()
    return text or default


def _parse_retry_count(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _source_queue_for_event(event: KnowledgeSyncEvent) -> str:
    return QUEUE_UPSERT if event.op_type == "UPSERT" else QUEUE_DELETE


def _build_amqp_message(
    aio_pika: Any,
    *,
    body: bytes,
    message_id: str | None,
    trace_id: str,
    retry_count: int,
    source_queue: str,
    extra_headers: dict[str, Any] | None = None,
) -> Any:
    headers: dict[str, Any] = {
        "x-trace-id": trace_id,
        "x-retry-count": retry_count,
        "x-source-queue": source_queue,
    }
    if extra_headers:
        headers.update(extra_headers)
    return aio_pika.Message(
        body=body,
        message_id=message_id,
        content_type="application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        headers=headers,
    )


async def declare_knowledge_topology(
    channel: Any,
    *,
    upsert_retry_ttl_ms: int = UPSERT_RETRY_TTL_MS,
    delete_retry_ttl_ms: int = DELETE_RETRY_TTL_MS,
    delivery_limit: int = DELIVERY_LIMIT,
) -> dict[str, Any]:
    """RabbitMQ 3.13 선언 순서를 지켜 5개 Quorum 큐 토폴로지를 선언한다.

    주의: `outbox-relay`와 `rag-worker`가 동일한 큐 토폴로지를 공유하므로
    `upsert_retry_ttl_ms`, `delete_retry_ttl_ms`, `delivery_limit` 기본값은 양쪽 서비스에서
    일관되게 유지되어야 한다(이미 선언된 큐와 인자가 다르면 `PRECONDITION_FAILED` 발생).

    선언 순서:
      1. Topic 익스체인지 `ops.knowledge.events`
      2. Quorum DLQ `rag.index.dlq` (DLX 대상으로 참조하기 전에 먼저 생성)
      3. 메인 Quorum 큐 `rag.index.upsert`, `rag.index.delete` (at-least-once, reject-publish)
      4. 고정 TTL Quorum 재시도 큐 `rag.index.upsert.retry`(30초), `rag.index.delete.retry`(10초)
    """
    aio_pika = _load_aio_pika()

    exchange = await channel.declare_exchange(
        EXCHANGE_KNOWLEDGE_EVENTS,
        aio_pika.ExchangeType.TOPIC,
        durable=True,
    )

    # RabbitMQ 3.13 at-least-once DLX 검증을 통과하려면 DLQ를 먼저 선언해야 한다.
    dlq_queue = await channel.declare_queue(
        QUEUE_DLQ,
        durable=True,
        arguments={
            "x-queue-type": "quorum",
        },
    )

    main_queue_args = {
        "x-queue-type": "quorum",
        "x-delivery-limit": delivery_limit,
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": QUEUE_DLQ,
        "x-dead-letter-strategy": "at-least-once",
        "x-overflow": "reject-publish",
    }

    upsert_queue = await channel.declare_queue(
        QUEUE_UPSERT,
        durable=True,
        arguments=dict(main_queue_args),
    )
    await upsert_queue.bind(exchange, routing_key=ROUTING_KEY_UPSERT)

    delete_queue = await channel.declare_queue(
        QUEUE_DELETE,
        durable=True,
        arguments=dict(main_queue_args),
    )
    await delete_queue.bind(exchange, routing_key=ROUTING_KEY_DELETE)

    upsert_retry_queue = await channel.declare_queue(
        QUEUE_UPSERT_RETRY,
        durable=True,
        arguments={
            "x-queue-type": "quorum",
            "x-message-ttl": upsert_retry_ttl_ms,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": QUEUE_UPSERT,
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
    )

    delete_retry_queue = await channel.declare_queue(
        QUEUE_DELETE_RETRY,
        durable=True,
        arguments={
            "x-queue-type": "quorum",
            "x-message-ttl": delete_retry_ttl_ms,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": QUEUE_DELETE,
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
    )

    return {
        "exchange": exchange,
        QUEUE_DLQ: dlq_queue,
        QUEUE_UPSERT: upsert_queue,
        QUEUE_DELETE: delete_queue,
        QUEUE_UPSERT_RETRY: upsert_retry_queue,
        QUEUE_DELETE_RETRY: delete_retry_queue,
    }


async def purge_knowledge_queues(amqp_url: str, *, connect_timeout_sec: float = 10.0) -> None:
    """테스트 격리를 위해 5개 큐 토폴로지를 보장한 뒤 큐를 모두 비운다."""
    aio_pika = _load_aio_pika()
    connection = await aio_pika.connect_robust(amqp_url, timeout=connect_timeout_sec)
    try:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        try:
            topology = await declare_knowledge_topology(channel)
            for queue_name in ALL_KNOWLEDGE_QUEUES:
                await topology[queue_name].purge()
        finally:
            await channel.close()
    finally:
        await connection.close()


class RabbitMQEventPublisher:
    """Publisher Confirm 기반 `EventPublisher` RabbitMQ 어댑터."""

    def __init__(
        self,
        amqp_url: str,
        *,
        connect_timeout_sec: float = 10.0,
        publish_timeout_sec: float = 10.0,
    ) -> None:
        self._amqp_url = amqp_url
        self._connect_timeout_sec = connect_timeout_sec
        self._publish_timeout_sec = publish_timeout_sec
        self._connection: Any = None
        self._channel: Any = None
        self._exchange: Any = None

    async def connect(self) -> None:
        aio_pika = _load_aio_pika()
        if self._connection is not None and not self._connection.is_closed:
            if self._channel is not None and not self._channel.is_closed and self._exchange is not None:
                return
        await self.close()
        connection = await aio_pika.connect_robust(
            self._amqp_url,
            timeout=self._connect_timeout_sec,
        )
        try:
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            topology = await declare_knowledge_topology(channel)
        except Exception:
            with suppress(Exception):
                await connection.close()
            raise
        self._connection = connection
        self._channel = channel
        self._exchange = topology["exchange"]

    async def publish(self, event: KnowledgeSyncEvent) -> None:
        # 브로커 전송 전에 200 KiB UTF-8 크기 제한을 먼저 검사한다.
        body = serialize_event_checked(event)
        if self._connection is None or self._connection.is_closed or self._channel is None or self._channel.is_closed:
            await self.connect()

        aio_pika = _load_aio_pika()
        msg = _build_amqp_message(
            aio_pika,
            body=body,
            message_id=str(event.event_id),
            trace_id=event.trace_id,
            retry_count=0,
            source_queue=_source_queue_for_event(event),
        )
        await self._exchange.publish(
            msg,
            routing_key=event.routing_key,
            mandatory=True,
            timeout=self._publish_timeout_sec,
        )

    async def close(self) -> None:
        channel = self._channel
        connection = self._connection
        self._channel = None
        self._exchange = None
        self._connection = None
        if channel is not None and not channel.is_closed:
            with suppress(Exception):
                await channel.close()
        if connection is not None and not connection.is_closed:
            with suppress(Exception):
                await connection.close()


@dataclass
class _ActiveSubscription:
    queue_name: str
    channel: Any
    queue: Any
    consumer_tag: str
    cancelled: bool = False


class RabbitMQEventConsumer:
    """Confirm-before-ACK 재시도·DLQ 이관을 보장하는 멀티 채널 RabbitMQ 컨슈머."""

    def __init__(
        self,
        amqp_url: str,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        connect_timeout_sec: float = 10.0,
        publish_timeout_sec: float = 10.0,
        drain_timeout_sec: float = 25.0,
    ) -> None:
        self._amqp_url = amqp_url
        self._max_retries = max_retries
        self._connect_timeout_sec = connect_timeout_sec
        self._publish_timeout_sec = publish_timeout_sec
        self._drain_timeout_sec = drain_timeout_sec
        self._connection: Any = None
        self._subscriptions: list[_ActiveSubscription] = []
        self._inflight_tasks: set[asyncio.Task[Any]] = set()
        self._connect_lock = asyncio.Lock()

    async def _ensure_connection(self) -> Any:
        aio_pika = _load_aio_pika()
        async with self._connect_lock:
            if self._connection is None or self._connection.is_closed:
                self._connection = await aio_pika.connect_robust(
                    self._amqp_url,
                    timeout=self._connect_timeout_sec,
                )
            return self._connection

    @staticmethod
    async def _cancel_subscription(subscription: _ActiveSubscription) -> None:
        if subscription.cancelled or subscription.channel.is_closed:
            return
        subscription.cancelled = True
        with suppress(Exception):
            await subscription.queue.cancel(subscription.consumer_tag)

    async def _transfer_then_ack(
        self,
        *,
        channel: Any,
        incoming: Any,
        target_queue: str,
        body: bytes,
        message_id: str | None,
        trace_id: str,
        retry_count: int,
        source_queue: str,
        error_code: str,
    ) -> None:
        """대상 큐의 Publisher Confirm을 확인한 뒤에 원본 메시지를 ACK해 최소 1회 전달을 보장한다."""
        aio_pika = _load_aio_pika()
        outbound = _build_amqp_message(
            aio_pika,
            body=body,
            message_id=message_id,
            trace_id=trace_id,
            retry_count=retry_count,
            source_queue=source_queue,
            extra_headers={"x-error-code": error_code},
        )
        # 대상 재시도 큐 또는 DLQ 발행에 대한 Publisher Confirm 대기
        await channel.default_exchange.publish(
            outbound,
            routing_key=target_queue,
            mandatory=True,
            timeout=self._publish_timeout_sec,
        )
        # Confirm 완료 후 원본 메시지 ACK
        await incoming.ack()

    async def _route_failure(
        self,
        *,
        channel: Any,
        incoming: Any,
        raw_body: bytes,
        retry_count: int,
        source_queue: str,
        target_queue: str,
        message_id: str | None,
        trace_id: str,
        error_code: str,
    ) -> None:
        await self._transfer_then_ack(
            channel=channel,
            incoming=incoming,
            target_queue=target_queue,
            body=raw_body,
            message_id=message_id,
            trace_id=trace_id,
            retry_count=retry_count + 1,
            source_queue=source_queue,
            error_code=error_code,
        )

    async def _execute_event_with_routing(
        self,
        *,
        subscription: _ActiveSubscription,
        incoming: Any,
        event: KnowledgeSyncEvent,
        raw_body: bytes,
        retry_count: int,
        source_queue: str,
        handler: EventHandler,
    ) -> None:
        queue_name = subscription.queue_name
        ctx = DeliveryContext(
            queue_name=queue_name,
            retry_count=retry_count,
            max_retries=self._max_retries,
        )
        try:
            await handler(event, ctx)
        except RequeueMessageError:
            logger.info(
                "정상 종료 중 메시지 재큐잉 (event_id=%s, queue=%s)",
                event.event_id,
                queue_name,
                extra={"event": "broker_shutdown_requeue", "queue_name": queue_name},
            )
            # 종료 중인 컨슈머로 재전달되어 x-delivery-limit가 소진되지 않도록 먼저 구독을 취소한다.
            await self._cancel_subscription(subscription)
            await incoming.nack(requeue=True)
            return
        except NonRetryableConsumerError as non_retry_exc:
            logger.error(
                "재시도 불가 컨슈머 오류 (event_id=%s, queue=%s, code=%s): %s",
                event.event_id,
                queue_name,
                non_retry_exc.error_code,
                non_retry_exc.message,
                extra={
                    "event": "broker_route_dlq",
                    "queue_name": queue_name,
                    "error_code": non_retry_exc.error_code,
                },
            )
            await self._route_failure(
                channel=subscription.channel,
                incoming=incoming,
                raw_body=raw_body,
                retry_count=retry_count,
                source_queue=source_queue,
                target_queue=QUEUE_DLQ,
                message_id=str(event.event_id),
                trace_id=event.trace_id,
                error_code=non_retry_exc.error_code,
            )
            return
        except RetryableConsumerError as retry_exc:
            target = QUEUE_DLQ if ctx.will_dead_letter else _RETRY_QUEUE_MAP[queue_name]
            logger.warning(
                "재시도 가능 컨슈머 오류 (event_id=%s, queue=%s, retry=%d/%d -> %s): %s",
                event.event_id,
                queue_name,
                retry_count,
                self._max_retries,
                target,
                retry_exc.message,
                extra={
                    "event": "broker_route_retry" if target != QUEUE_DLQ else "broker_route_dlq",
                    "queue_name": queue_name,
                    "target_queue": target,
                    "error_code": retry_exc.error_code,
                    "retry_count": retry_count + 1,
                },
            )
            await self._route_failure(
                channel=subscription.channel,
                incoming=incoming,
                raw_body=raw_body,
                retry_count=retry_count,
                source_queue=source_queue,
                target_queue=target,
                message_id=str(event.event_id),
                trace_id=event.trace_id,
                error_code=retry_exc.error_code,
            )
            return
        except Exception as unexpected_exc:
            target = QUEUE_DLQ if ctx.will_dead_letter else _RETRY_QUEUE_MAP[queue_name]
            logger.exception(
                "예기치 않은 컨슈머 오류 (event_id=%s, queue=%s -> %s): %s",
                event.event_id,
                queue_name,
                target,
                unexpected_exc,
                extra={
                    "event": "broker_unexpected_error",
                    "queue_name": queue_name,
                    "target_queue": target,
                    "error_code": SyncErrorCode.WORKER_ERROR.value,
                },
            )
            await self._route_failure(
                channel=subscription.channel,
                incoming=incoming,
                raw_body=raw_body,
                retry_count=retry_count,
                source_queue=source_queue,
                target_queue=target,
                message_id=str(event.event_id),
                trace_id=event.trace_id,
                error_code=SyncErrorCode.WORKER_ERROR.value,
            )
            return

        await incoming.ack()

    async def _handle_delivery(
        self,
        *,
        subscription: _ActiveSubscription,
        incoming: Any,
        handler: EventHandler,
    ) -> None:
        """수신 메시지 1건을 파싱·실행하고 실패 유형에 따라 재시도 큐·DLQ·재큐잉으로 분기한다."""
        current = asyncio.current_task()
        if current is not None:
            self._inflight_tasks.add(current)

        queue_name = subscription.queue_name
        channel = subscription.channel
        headers = dict(incoming.headers or {})
        retry_count = _parse_retry_count(headers.get("x-retry-count", 0))
        source_queue = _decode_header_str(headers.get("x-source-queue"), queue_name)
        header_trace_id = _decode_header_str(headers.get("x-trace-id"), "")
        raw_body = bytes(incoming.body)

        trace_token = trace_id_var.set(header_trace_id or None)
        try:
            try:
                event = KnowledgeSyncEvent.model_validate_json(raw_body)
            except (ValidationError, ValueError) as parse_exc:
                logger.error(
                    "유효하지 않은 KnowledgeSyncEvent 페이로드 수신 (queue=%s); 즉시 DLQ로 이관: %s",
                    queue_name,
                    parse_exc,
                    extra={
                        "event": "broker_invalid_payload",
                        "queue_name": queue_name,
                        "error_code": SyncErrorCode.INVALID_EVENT_PAYLOAD.value,
                    },
                )
                await self._route_failure(
                    channel=channel,
                    incoming=incoming,
                    raw_body=raw_body,
                    retry_count=retry_count,
                    source_queue=source_queue,
                    target_queue=QUEUE_DLQ,
                    message_id=incoming.message_id,
                    trace_id=header_trace_id or "unknown",
                    error_code=SyncErrorCode.INVALID_EVENT_PAYLOAD.value,
                )
                return

            trace_id_var.reset(trace_token)
            trace_token = trace_id_var.set(event.trace_id)

            await self._execute_event_with_routing(
                subscription=subscription,
                incoming=incoming,
                event=event,
                raw_body=raw_body,
                retry_count=retry_count,
                source_queue=source_queue,
                handler=handler,
            )
        except Exception:
            logger.exception(
                "AMQP 메시지 확정·이관 실패 (queue=%s); 브로커 재전달을 위해 unacked 상태로 복귀",
                queue_name,
            )
            if not channel.is_closed:
                await asyncio.sleep(0.5)
                if not channel.is_closed:
                    with suppress(Exception):
                        await incoming.nack(requeue=True)
        finally:
            trace_id_var.reset(trace_token)
            if current is not None:
                self._inflight_tasks.discard(current)

    async def start(
        self,
        queue_name: str,
        handler: EventHandler,
        *,
        prefetch_count: int,
    ) -> None:
        if queue_name not in _RETRY_QUEUE_MAP:
            raise ValueError(f"Unsupported main consumption queue: {queue_name}")

        connection = await self._ensure_connection()
        # 큐 구독마다 독립 AMQP 채널을 할당한다.
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        try:
            await channel.set_qos(prefetch_count=max(1, prefetch_count))
            topology = await declare_knowledge_topology(channel)
            queue = topology[queue_name]
            consumer_tag = f"{queue_name}-{uuid.uuid4().hex[:12]}"
            subscription = _ActiveSubscription(
                queue_name=queue_name,
                channel=channel,
                queue=queue,
                consumer_tag=consumer_tag,
            )

            async def _on_message(incoming: Any) -> None:
                await self._handle_delivery(
                    subscription=subscription,
                    incoming=incoming,
                    handler=handler,
                )

            registered_tag = await queue.consume(
                _on_message,
                no_ack=False,
                consumer_tag=consumer_tag,
            )
            subscription.consumer_tag = registered_tag
            self._subscriptions.append(subscription)
            logger.info(
                "RabbitMQ 컨슈머 시작 (queue=%s, prefetch_count=%d)",
                queue_name,
                prefetch_count,
                extra={"event": "consumer_started", "queue_name": queue_name},
            )
        except Exception:
            if not channel.is_closed:
                with suppress(Exception):
                    await channel.close()
            raise

    async def stop(self) -> None:
        subscriptions = list(self._subscriptions)
        self._subscriptions.clear()

        # 신규 수신을 막기 위해 활성 컨슈머 구독부터 취소한다.
        for sub in subscriptions:
            await self._cancel_subscription(sub)

        # 종료 유예 시간 안에 처리 중인 핸들러를 마무리한다.
        pending = [t for t in list(self._inflight_tasks) if not t.done()]
        if pending:
            _done, still_pending = await asyncio.wait(pending, timeout=self._drain_timeout_sec)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)

        # 채널과 커넥션을 정리한다.
        for sub in subscriptions:
            if not sub.channel.is_closed:
                with suppress(Exception):
                    await sub.channel.close()

        connection = self._connection
        self._connection = None
        if connection is not None and not connection.is_closed:
            with suppress(Exception):
                await connection.close()
