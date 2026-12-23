from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress

from app.ops.common.config import RelaySettings, get_relay_settings, validate_relay_settings
from app.ops.worker.service import OutboxRelay
from app.shared.broker.protocol import EventPublisher
from app.shared.broker.rabbitmq import RabbitMQEventPublisher
from app.shared.db.sqlalchemy import (
    create_async_pg_engine,
    create_session_factory,
    probe_engine_startup,
)
from app.shared.runtime.logging import configure_logging

logger = logging.getLogger(__name__)


async def run_relay(
    settings: RelaySettings | None = None,
    *,
    publisher: EventPublisher | None = None,
    shutdown_event: asyncio.Event | None = None,
    drain_timeout_sec: float = 13.0,
) -> None:
    cfg = settings or get_relay_settings()
    configure_logging(
        cfg.service_name,
        cfg.log_level,
        log_format=cfg.log_format,
        app_env=cfg.app_env,
    )
    validate_relay_settings(cfg)

    ops_engine = create_async_pg_engine(
        cfg.ops_db_dsn,
        pool_size=cfg.relay_db_pool_size,
        max_overflow=cfg.relay_db_max_overflow,
    )
    ops_session_factory = create_session_factory(ops_engine)
    pub = publisher or RabbitMQEventPublisher(cfg.rabbitmq_url)
    owns_publisher = publisher is None
    stop_signal = shutdown_event or asyncio.Event()
    relay = OutboxRelay(
        session_factory=ops_session_factory,
        publisher=pub,
        poll_interval_sec=cfg.poll_interval_sec,
        batch_size=cfg.batch_size,
        lease_timeout_sec=cfg.lease_timeout_sec,
        backoff_min_sec=cfg.backoff_min_sec,
        backoff_max_sec=cfg.backoff_max_sec,
        heartbeat_path=cfg.heartbeat_path,
    )

    def _on_signal() -> None:
        stop_signal.set()
        relay.request_stop()

    if shutdown_event is None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, _on_signal)

    try:
        await probe_engine_startup(ops_engine, timeout_sec=5.0)

        # 하트비트 기록 전 백오프로 초기 연결을 재시도한다.
        # 기동 직후 포트 경합은 복구하고, 잘못된 브로커 URL은 비정상 상태로 남긴다.
        backoff_sec = min(1.0, cfg.backoff_max_sec) if cfg.backoff_min_sec <= 0 else cfg.backoff_min_sec
        while not stop_signal.is_set():
            try:
                await pub.connect()
                break
            except Exception as exc:  # noqa: BLE001 - 초기 브로커 연결 실패 백오프 재시도
                logger.warning(
                    "outbox-relay RabbitMQ 초기 연결 실패; %.1f초 후 재시도: %s",
                    backoff_sec,
                    exc,
                    extra={"event": "relay_connect_retry"},
                )
                with suppress(Exception):
                    await pub.close()
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_signal.wait(), timeout=backoff_sec)
                backoff_sec = min(5.0, max(0.1, backoff_sec * 2.0))

        if stop_signal.is_set():
            return

        relay_task = relay.start()
        shutdown_waiter = asyncio.create_task(stop_signal.wait(), name="outbox-relay-shutdown-waiter")
        try:
            done, _pending = await asyncio.wait(
                {relay_task, shutdown_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if shutdown_waiter in done:
                logger.info(
                    "outbox-relay 종료 신호 수신; %.1f초 안에 마무리 중",
                    drain_timeout_sec,
                    extra={"event": "relay_draining"},
                )
                await relay.stop(drain_timeout_sec=drain_timeout_sec)
            else:
                await relay_task
        except asyncio.CancelledError:
            await relay.stop(drain_timeout_sec=drain_timeout_sec)
            raise
        finally:
            if not shutdown_waiter.done():
                shutdown_waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await shutdown_waiter
    finally:
        if owns_publisher:
            with suppress(Exception):
                await pub.close()
        with suppress(Exception):
            await ops_engine.dispose()


def main() -> None:
    asyncio.run(run_relay())


if __name__ == "__main__":
    main()
