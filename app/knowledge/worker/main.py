from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress
from pathlib import Path

from app.knowledge.common.config import (
    KnowledgeWorkerSettings,
    get_knowledge_worker_settings,
    validate_worker_settings,
)
from app.knowledge.common.ml_client import LiteLLMEmbeddings
from app.knowledge.worker.indexer import KnowledgeIndexer
from app.shared.broker.protocol import QUEUE_DELETE, QUEUE_UPSERT
from app.shared.broker.rabbitmq import RabbitMQEventConsumer
from app.shared.db.sqlalchemy import (
    create_async_pg_engine,
    create_session_factory,
    probe_engine_startup,
)
from app.shared.runtime.heartbeat import touch_heartbeat_file
from app.shared.runtime.logging import configure_logging

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SEC = 10.0


def _touch_heartbeat(path: Path | None) -> None:
    touch_heartbeat_file(path, label="워커")


async def _heartbeat_loop(path: Path | None, shutdown_event: asyncio.Event) -> None:
    """유휴 상태에서도 10초마다 워커 하트비트 파일을 갱신한다."""
    _touch_heartbeat(path)
    while not shutdown_event.is_set():
        with suppress(TimeoutError):
            await asyncio.wait_for(shutdown_event.wait(), timeout=HEARTBEAT_INTERVAL_SEC)
        if not shutdown_event.is_set():
            _touch_heartbeat(path)


async def run_worker(settings: KnowledgeWorkerSettings | None = None) -> None:
    cfg = settings or get_knowledge_worker_settings()
    configure_logging(
        cfg.service_name,
        cfg.log_level,
        log_format=cfg.log_format,
        app_env=cfg.app_env,
    )
    validate_worker_settings(cfg)

    heartbeat_path = Path(cfg.heartbeat_path) if cfg.heartbeat_path else None
    shutdown_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, shutdown_event.set)

    worker_engine = create_async_pg_engine(
        cfg.knowledge_db_dsn,
        pool_size=cfg.knowledge_db_pool_size,
        max_overflow=cfg.knowledge_db_max_overflow,
    )
    worker_session_factory = create_session_factory(worker_engine)
    embeddings = LiteLLMEmbeddings(
        base_url=cfg.litellm_ml_base_url,
        api_key=cfg.litellm_master_key,
        model=cfg.embed_alias,
        embed_batch_size=cfg.embed_batch_size,
        connect_timeout_sec=cfg.ml_connect_timeout_sec,
        query_timeout_sec=cfg.embed_query_timeout_sec,
        batch_timeout_sec=cfg.embed_batch_timeout_sec,
    )
    indexer = KnowledgeIndexer(
        session_factory=worker_session_factory,
        embeddings=embeddings,
        embed_max_concurrency=cfg.embed_max_concurrency,
        embed_batch_size=cfg.embed_batch_size,
        max_chunk_chars=cfg.max_chunk_chars,
        chunk_overlap=cfg.chunk_overlap,
        shutdown_event=shutdown_event,
    )

    # 독립 AMQP 컨슈머·채널로 DELETE 처리가 UPSERT 적체에 막히지 않게 분리한다.
    # 임베딩 배치 타임아웃(30s)과 Docker stop_grace_period(40s) 사이에 맞춰 드레인 한도를 33s로 둔다.
    upsert_consumer = RabbitMQEventConsumer(
        cfg.rabbitmq_url,
        max_retries=cfg.broker_max_retries,
        drain_timeout_sec=cfg.worker_drain_timeout_sec,
    )
    delete_consumer = RabbitMQEventConsumer(
        cfg.rabbitmq_url,
        max_retries=cfg.broker_max_retries,
        drain_timeout_sec=cfg.worker_drain_timeout_sec,
    )

    heartbeat_task: asyncio.Task[None] | None = None
    try:
        await probe_engine_startup(worker_engine, timeout_sec=5.0)

        # `rabbitmq-diagnostics ping` 성공 직후 :5672 리스너가 아직 바인딩 중일 수 있어 백오프로 재시도한다.
        backoff_sec = 1.0
        while not shutdown_event.is_set():
            try:
                # 두 연결이 신규 Quorum 큐를 동시에 선언하며 경합하지 않도록 순차 시작한다.
                await upsert_consumer.start(QUEUE_UPSERT, indexer.handle_event, prefetch_count=1)
                await delete_consumer.start(QUEUE_DELETE, indexer.handle_event, prefetch_count=8)
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "rag-worker RabbitMQ 초기 연결 실패; %.1f초 후 재시도: %s",
                    backoff_sec,
                    exc,
                    extra={"event": "rag_worker_connect_retry"},
                )
                await asyncio.gather(
                    upsert_consumer.stop(),
                    delete_consumer.stop(),
                    return_exceptions=True,
                )
                with suppress(TimeoutError):
                    await asyncio.wait_for(shutdown_event.wait(), timeout=backoff_sec)
                backoff_sec = min(5.0, backoff_sec * 2.0)

        if shutdown_event.is_set():
            return

        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(heartbeat_path, shutdown_event),
            name="rag-worker-heartbeat",
        )
        logger.info(
            "rag-worker 준비 완료 (upsert prefetch=1, delete prefetch=8, embed_batch=%d, embed_concurrency=%d)",
            cfg.embed_batch_size,
            cfg.embed_max_concurrency,
            extra={"event": "rag_worker_started"},
        )

        await shutdown_event.wait()
        logger.info(
            "rag-worker 종료 신호 수신; 진행 중인 메시지 마무리 중",
            extra={"event": "rag_worker_draining"},
        )
    finally:
        shutdown_event.set()
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task

        await asyncio.gather(
            upsert_consumer.stop(),
            delete_consumer.stop(),
            return_exceptions=True,
        )
        indexer.close()
        with suppress(Exception):
            await embeddings.aclose()
        with suppress(Exception):
            await worker_engine.dispose()
        logger.info("rag-worker 정상 종료", extra={"event": "rag_worker_stopped"})


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
