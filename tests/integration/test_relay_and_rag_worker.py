from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse

import aio_pika
import httpx
import pytest

from app.knowledge.api.main import create_retrieval_app
from app.knowledge.config import KnowledgeWorkerSettings, validate_worker_settings
from app.knowledge.worker.indexer import KnowledgeIndexer
from app.ops.main import create_app
from app.ops.retrieval_client import RetrievalClient
from app.relay.config import RelaySettings
from app.relay.main import run_relay
from app.relay.worker import OutboxRelay
from app.shared.broker.protocol import (
    EXCHANGE_KNOWLEDGE_EVENTS,
    QUEUE_DELETE,
    QUEUE_DELETE_RETRY,
    QUEUE_DLQ,
    QUEUE_UPSERT,
    QUEUE_UPSERT_RETRY,
    DeliveryContext,
)
from app.shared.broker.rabbitmq import (
    RabbitMQEventConsumer,
    RabbitMQEventPublisher,
    declare_knowledge_topology,
)
from app.shared.content import compute_content_hash
from app.shared.database import create_knowledge_pool, create_ops_pool
from app.shared.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    EventMetadata,
    EventPayload,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.logging import trace_id_var
from app.shared.ml_client import MLServiceUnavailableError
from app.shared.sqlalchemy import create_async_pg_engine, create_session_factory
from tests.conftest import FakeEmbeddings, FakeReranker
from tests.integration.helpers import (
    ADMIN_HEADERS,
    INTERNAL_TOKEN,
    get_queue_one_message,
    make_ops_settings,
    make_retrieval_settings,
    wait_until,
)


@pytest.mark.asyncio
async def test_delete_queue_bypasses_heavy_upsert_backlog_within_5s(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    embed_gate = asyncio.Event()
    embed_gate.set()  # Initially open to index target docs.
    blocked_upsert_entered = asyncio.Event()

    async def _on_embed(texts: list[str]) -> None:
        if any("대량백로그" in t for t in texts):
            blocked_upsert_entered.set()

    embeddings = FakeEmbeddings(gate_event=embed_gate, on_embed_documents=_on_embed)

    relay_pool = create_ops_pool(ops_test_db_dsn, min_size=1, max_size=2)
    worker_pool = create_knowledge_pool(knowledge_test_db_dsn, min_size=1, max_size=4)
    relay_engine = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=2)
    publisher = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
    upsert_consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
    delete_consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)

    await relay_pool.open(wait=True)
    await worker_pool.open(wait=True)
    await publisher.connect()

    relay = OutboxRelay(
        session_factory=create_session_factory(relay_engine),
        publisher=publisher,
        poll_interval_sec=0.05,
        batch_size=30,
        heartbeat_path=None,
    )
    indexer = KnowledgeIndexer(session_factory=create_session_factory(worker_engine), embeddings=embeddings)
    ops_app = create_app(
        settings=make_ops_settings(ops_test_db_dsn),
        open_db_pool=True,
        open_redis=False,
    )

    try:
        await upsert_consumer.start(QUEUE_UPSERT, indexer.handle_event, prefetch_count=1)
        await delete_consumer.start(QUEUE_DELETE, indexer.handle_event, prefetch_count=8)
        relay.start()

        async with ops_app.router.lifespan_context(ops_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ops_app),
                base_url="http://ops-test",
            ) as client:
                # 1. Index a board post and policy doc cleanly before stalling UPSERTs
                post_resp = await client.post(
                    "/api/v1/posts",
                    json={
                        "title": "긴급 삭제 대상 공지",
                        "content": "대량 백로그 중에도 즉시 삭제되어야 하는 공지입니다.",
                        "category": "NOTICE",
                    },
                    headers=ADMIN_HEADERS,
                )
                assert post_resp.status_code == 201
                target_post_id = post_resp.json()["id"]

                pol_resp = await client.post(
                    "/api/v1/policies",
                    json={
                        "doc_code": "POL-FASTDEL",
                        "title": "긴급 삭제 대상 규정",
                        "content_md": "# 긴급 삭제 대상 규정\n## 제1조\n즉시 삭제 대상입니다.",
                    },
                    headers=ADMIN_HEADERS,
                )
                assert pol_resp.status_code == 201

                async def _both_indexed() -> bool:
                    async with worker_pool.connection() as conn, conn.cursor() as cur:
                        await cur.execute(
                            """
                            SELECT COUNT(*) FROM knowledge.rag_chunks
                            WHERE is_active = TRUE
                              AND (
                                  (source_type = 'BOARD_POST' AND source_key = %s)
                                  OR (source_type = 'POLICY_DOC' AND source_key = 'POL-FASTDEL')
                              )
                            """,
                            (str(target_post_id),),
                        )
                        return (await cur.fetchone())[0] >= 2

                await wait_until(_both_indexed, timeout_sec=5.0, description="initial docs indexed")

                # 2. Stall embedding calls (simulating slow Infinity / massive UPSERT backlog)
                embed_gate.clear()

                # Enqueue 12 heavy UPSERT posts that pile up in rag.index.upsert
                for idx in range(12):
                    r = await client.post(
                        "/api/v1/posts",
                        json={
                            "title": f"대량백로그 문서 {idx}",
                            "content": f"대량백로그 본문 {idx} " + ("상세 내용입니다. " * 20),
                            "category": "OPS",
                        },
                        headers=ADMIN_HEADERS,
                    )
                    assert r.status_code == 201

                # Wait until the first backlog UPSERT is blocked inside embeddings
                async def _upsert_stalled() -> bool:
                    async with relay_pool.connection() as conn, conn.cursor() as cur:
                        await cur.execute(
                            "SELECT COUNT(*) FROM ops.domain_outbox WHERE status = 'PUBLISHED'"
                        )
                        return (await cur.fetchone())[0] >= 14

                await wait_until(_upsert_stalled, timeout_sec=5.0, description="backlog UPSERTs published")
                assert not embed_gate.is_set()

                # 3. Issue DELETEs while UPSERT channel is completely stalled -> MUST finish <= 5s!
                t0 = time.perf_counter()
                del_post = await client.delete(f"/api/v1/posts/{target_post_id}", headers=ADMIN_HEADERS)
                del_pol = await client.delete("/api/v1/policies/POL-FASTDEL", headers=ADMIN_HEADERS)
                assert del_post.status_code == 204
                assert del_pol.status_code == 204

                async def _both_deleted_while_upsert_stalled() -> bool:
                    async with worker_pool.connection() as conn, conn.cursor() as cur:
                        await cur.execute(
                            """
                            SELECT COUNT(*) FROM knowledge.rag_chunks
                            WHERE is_active = TRUE
                              AND (
                                  (source_type = 'BOARD_POST' AND source_key = %s)
                                  OR (source_type = 'POLICY_DOC' AND source_key = 'POL-FASTDEL')
                              )
                            """,
                            (str(target_post_id),),
                        )
                        active_cnt = (await cur.fetchone())[0]
                        await cur.execute(
                            """
                            SELECT COUNT(*) FROM knowledge.source_sync_state
                            WHERE last_op_rank = 1
                              AND last_content_hash IS NULL
                              AND (
                                  (source_type = 'BOARD_POST' AND source_key = %s)
                                  OR (source_type = 'POLICY_DOC' AND source_key = 'POL-FASTDEL')
                              )
                            """,
                            (str(target_post_id),),
                        )
                        tombstone_cnt = (await cur.fetchone())[0]
                        return active_cnt == 0 and tombstone_cnt == 2

                await wait_until(
                    _both_deleted_while_upsert_stalled,
                    timeout_sec=5.0,
                    description="DELETE bypasses stalled UPSERT backlog",
                )
                elapsed = time.perf_counter() - t0
                assert elapsed < 5.0
                # Confirm UPSERT gate is STILL stalled while DELETE already succeeded!
                assert not embed_gate.is_set()
                assert not blocked_upsert_entered.is_set()
    finally:
        embed_gate.set()
        await relay.stop(drain_timeout_sec=5.0)
        await asyncio.gather(upsert_consumer.stop(), delete_consumer.stop(), return_exceptions=True)
        indexer.close()
        await publisher.close()
        await worker_engine.dispose()
        await relay_engine.dispose()
        await worker_pool.close()
        await relay_pool.close()


@pytest.mark.asyncio
async def test_monotonic_ordering_tombstone_failure_isolation_retry_dlq_and_microbatch_shutdown(
    migrated_test_db: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    worker_pool = create_knowledge_pool(knowledge_test_db_dsn, min_size=1, max_size=4)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=2)
    worker_sf = create_session_factory(worker_engine)
    await worker_pool.open(wait=True)

    embeddings = FakeEmbeddings()
    indexer = KnowledgeIndexer(session_factory=worker_sf, embeddings=embeddings)

    try:
        # 1. Reverse-order UPSERT blocked (v2 committed -> stale v1 makes 0 embedding calls)
        v2_evt = KnowledgeSyncEvent(
            source_type="BOARD_POST",
            source_key="100",
            source_record_id=100,
            source_version=2,
            op_type="UPSERT",
            op_rank=0,
            content_hash=compute_content_hash("v2 body"),
            trace_id="a" * 32,
            payload=EventPayload(
                title="제목 v2",
                body="최신 v2 본문입니다.",
                metadata=EventMetadata(department="총무팀", category="NOTICE"),
            ),
        )
        await indexer.handle_event(v2_evt, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        calls_after_v2 = embeddings.embed_documents_calls
        assert calls_after_v2 == 1

        stale_v1_evt = KnowledgeSyncEvent(
            source_type="BOARD_POST",
            source_key="100",
            source_record_id=100,
            source_version=1,
            op_type="UPSERT",
            op_rank=0,
            content_hash=compute_content_hash("v1 body"),
            trace_id="b" * 32,
            payload=EventPayload(
                title="구버전 v1",
                body="오래된 v1 본문입니다.",
                metadata=EventMetadata(department="총무팀", category="NOTICE"),
            ),
        )
        await indexer.handle_event(stale_v1_evt, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        assert embeddings.embed_documents_calls == calls_after_v2  # Short-circuited pre-embed!

        # 2. Same-version DELETE (v=2, rank=1) > UPSERT (v=2, rank=0), then late UPSERT (v=2, rank=0) blocked
        del_v2_evt = KnowledgeSyncEvent(
            source_type="BOARD_POST",
            source_key="100",
            source_record_id=100,
            source_version=2,
            op_type="DELETE",
            op_rank=1,
            content_hash=None,
            trace_id="c" * 32,
            payload=None,
        )
        await indexer.handle_event(del_v2_evt, DeliveryContext(queue_name=QUEUE_DELETE, retry_count=0))
        await indexer.handle_event(v2_evt, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        assert embeddings.embed_documents_calls == calls_after_v2  # Blocked by tombstone (2, 1)!

        async with worker_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM knowledge.rag_chunks WHERE source_key = '100' AND is_active = TRUE"
            )
            assert (await cur.fetchone())[0] == 0

        # 3. Out-of-order DELETE arriving first creates tombstone -> delayed UPSERT v1 does NOT resurrect
        early_del = KnowledgeSyncEvent(
            source_type="POLICY_DOC",
            source_key="POL-EARLY-DEL",
            source_record_id=501,
            source_version=1,
            op_type="DELETE",
            op_rank=1,
            content_hash=None,
            trace_id="d" * 32,
            payload=None,
        )
        await indexer.handle_event(early_del, DeliveryContext(queue_name=QUEUE_DELETE, retry_count=0))

        late_upsert = KnowledgeSyncEvent(
            source_type="POLICY_DOC",
            source_key="POL-EARLY-DEL",
            source_record_id=501,
            source_version=1,
            op_type="UPSERT",
            op_rank=0,
            content_hash=compute_content_hash("resurrect attempt"),
            trace_id="e" * 32,
            payload=EventPayload(
                title="부활 시도 규정",
                body="# 부활 금지",
                metadata=EventMetadata(doc_code="POL-EARLY-DEL", effective_date="2026-12-16"),
            ),
        )
        calls_before_late = embeddings.embed_documents_calls
        await indexer.handle_event(late_upsert, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        assert embeddings.embed_documents_calls == calls_before_late
        async with worker_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM knowledge.rag_chunks WHERE source_key = 'POL-EARLY-DEL'"
            )
            assert (await cur.fetchone())[0] == 0
            await cur.execute(
                """
                SELECT last_source_version, last_op_rank, last_content_hash, last_status
                FROM knowledge.source_sync_state
                WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-EARLY-DEL'
                """
            )
            assert await cur.fetchone() == (1, 1, None, "SYNCED")

        # 4. Failure isolation + sentinel (0,0) anti-self-deadlock + RabbitMQ retry & DLQ routing
        flaky_emb = FakeEmbeddings(fail_with=MLServiceUnavailableError("infinity temporarily down"))
        flaky_indexer = KnowledgeIndexer(session_factory=worker_sf, embeddings=flaky_emb)
        consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
        publisher = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
        await publisher.connect()
        try:
            await consumer.start(QUEUE_UPSERT, flaky_indexer.handle_event, prefetch_count=1)

            sentinel_evt = KnowledgeSyncEvent(
                source_type="BOARD_POST",
                source_key="200",
                source_record_id=200,
                source_version=1,
                op_type="UPSERT",
                op_rank=0,
                content_hash=compute_content_hash("sentinel retry test"),
                trace_id="f" * 32,
                payload=EventPayload(
                    title="센티넬 재시도 테스트",
                    body="첫 시도 실패 후 재시도 시 자가 교착 없이 성공해야 합니다.",
                    metadata=EventMetadata(department="인프라팀", category="OPS"),
                ),
            )
            await publisher.publish(sentinel_evt)

            # Confirm message transferred to rag.index.upsert.retry with x-retry-count=1 (Confirm -> ACK)
            retry_msg = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_UPSERT_RETRY, timeout_sec=5.0)
            assert retry_msg.headers["x-retry-count"] == 1
            assert retry_msg.headers["x-source-queue"] == QUEUE_UPSERT
            assert retry_msg.headers["x-error-code"] == "ml_service_unavailable"
            assert retry_msg.headers["x-trace-id"] == "f" * 32

            # Verify sentinel (0, 0) recorded in knowledge.source_sync_state (watermark NOT advanced!)
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT last_source_version, last_op_rank, last_content_hash,
                           last_status, last_error_code, retry_count
                    FROM knowledge.source_sync_state
                    WHERE source_type = 'BOARD_POST' AND source_key = '200'
                    """
                )
                assert await cur.fetchone() == (0, 0, None, "FAILED", "ml_service_unavailable", 1)

            # Now recover embeddings and replay event -> (1, 0) > (0, 0) succeeds without self-deadlock!
            flaky_emb.fail_with = None
            await publisher.publish(sentinel_evt)

            async def _sentinel_recovered() -> bool:
                async with worker_pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        """
                        SELECT last_source_version, last_op_rank, last_status, last_error_code, retry_count
                        FROM knowledge.source_sync_state
                        WHERE source_type = 'BOARD_POST' AND source_key = '200'
                        """
                    )
                    return await cur.fetchone() == (1, 0, "SYNCED", None, 0)

            await wait_until(_sentinel_recovered, timeout_sec=5.0, description="sentinel recovery synced")

            # 5. Retry exhausted (x-retry-count=4) -> DLQ + source_sync_state DEAD_LETTER (watermark stays at v1!)
            flaky_emb.fail_with = MLServiceUnavailableError("permanent ml outage")
            dlq_v2_evt = KnowledgeSyncEvent(
                source_type="BOARD_POST",
                source_key="200",
                source_record_id=200,
                source_version=2,
                op_type="UPSERT",
                op_rank=0,
                content_hash=compute_content_hash("v2 dlq body"),
                trace_id="1" * 32,
                payload=EventPayload(
                    title="DLQ 테스트 v2",
                    body="재시도 소진 시 DLQ로 이관됩니다.",
                    metadata=EventMetadata(department="인프라팀", category="OPS"),
                ),
            )
            raw_conn = await aio_pika.connect_robust(clean_rabbitmq_test_vhost, timeout=5.0)
            try:
                raw_ch = await raw_conn.channel(publisher_confirms=True, on_return_raises=True)
                topology = await declare_knowledge_topology(raw_ch)
                exchange = topology["exchange"]
                await exchange.publish(
                    aio_pika.Message(
                        body=serialize_event_checked(dlq_v2_evt),
                        message_id=str(dlq_v2_evt.event_id),
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        headers={
                            "x-trace-id": dlq_v2_evt.trace_id,
                            "x-retry-count": 4,  # will_dead_letter == True
                            "x-source-queue": QUEUE_UPSERT,
                        },
                    ),
                    routing_key=dlq_v2_evt.routing_key,
                    mandatory=True,
                )
                # Also publish malformed JSON -> immediate DLQ
                await exchange.publish(
                    aio_pika.Message(
                        body=b"{not-valid-json",
                        message_id=str(uuid.uuid4()),
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        headers={
                            "x-trace-id": "2" * 32,
                            "x-retry-count": 0,
                            "x-source-queue": QUEUE_UPSERT,
                        },
                    ),
                    routing_key="ops.knowledge.upsert",
                    mandatory=True,
                )
            finally:
                await raw_conn.close()

            dlq_msgs = [
                await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DLQ, timeout_sec=5.0),
                await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DLQ, timeout_sec=5.0),
            ]
            dlq_codes = {m.headers.get("x-error-code") for m in dlq_msgs}
            assert dlq_codes == {"ml_service_unavailable", "invalid_event_payload"}

            # Watermark for board_post:200 MUST still be (1, 0), NOT (2, 0), with DEAD_LETTER status!
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT last_source_version, last_op_rank, last_status, last_error_code, retry_count
                    FROM knowledge.source_sync_state
                    WHERE source_type = 'BOARD_POST' AND source_key = '200'
                    """
                )
                assert await cur.fetchone() == (1, 0, "DEAD_LETTER", "ml_service_unavailable", 5)

            # 6. Micro-batch shutdown boundary triggers nack(requeue=True) cleanly without recording FAILED
            await consumer.stop()
            shutdown_evt = asyncio.Event()
            batch_counter = 0

            async def _trigger_shutdown_after_first_batch(_texts: list[str]) -> None:
                nonlocal batch_counter
                batch_counter += 1
                if batch_counter == 1:
                    shutdown_evt.set()

            shutdown_indexer = KnowledgeIndexer(
                session_factory=worker_sf,
                embeddings=FakeEmbeddings(on_embed_documents=_trigger_shutdown_after_first_batch),
                embed_batch_size=2,
                max_chunk_chars=120,
                chunk_overlap=20,
                shutdown_event=shutdown_evt,
            )
            requeue_consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
            try:
                await requeue_consumer.start(QUEUE_UPSERT, shutdown_indexer.handle_event, prefetch_count=1)
                long_body = "\n".join(
                    f"## 제{i}조 (조항 {i})\n긴 규정 본문 내용입니다. 배치 경계 종료 테스트 문장 {i}."
                    for i in range(1, 6)
                )
                multi_batch_evt = KnowledgeSyncEvent(
                    source_type="POLICY_DOC",
                    source_key="POL-MICROBATCH",
                    source_record_id=777,
                    source_version=1,
                    op_type="UPSERT",
                    op_rank=0,
                    content_hash=compute_content_hash(long_body),
                    trace_id="3" * 32,
                    payload=EventPayload(
                        title="마이크로 배치 드레인 규정",
                        body=long_body,
                        metadata=EventMetadata(doc_code="POL-MICROBATCH", effective_date="2026-12-16"),
                    ),
                )
                await publisher.publish(multi_batch_evt)
                await asyncio.wait_for(shutdown_evt.wait(), timeout=5.0)
                await asyncio.sleep(0.2)
            finally:
                await requeue_consumer.stop()
                shutdown_indexer.close()

            # Because shutdown fired between batch 1 & batch 2, message was requeued (still in rag.index.upsert)
            # and NO FAILED row was written for POL-MICROBATCH!
            requeued_msg = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_UPSERT, timeout_sec=5.0)
            assert requeued_msg.message_id == str(multi_batch_evt.event_id)
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT COUNT(*) FROM knowledge.source_sync_state WHERE source_key = 'POL-MICROBATCH'"
                )
                assert (await cur.fetchone())[0] == 0
        finally:
            await consumer.stop()
            flaky_indexer.close()
            await publisher.close()
    finally:
        indexer.close()
        await worker_engine.dispose()
        await worker_pool.close()


@pytest.mark.asyncio
async def test_outbox_relay_stale_lease_dead_letter_mid_batch_recovery_and_oversize_dlq(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    relay_pool = create_ops_pool(ops_test_db_dsn, min_size=1, max_size=2)
    relay_engine = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    relay_sf = create_session_factory(relay_engine)
    publisher = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
    await relay_pool.open(wait=True)
    await publisher.connect()

    try:
        # 1. Insert stale recoverable PUBLISHING (>60s), fresh PUBLISHING, and exhausted stale PUBLISHING (4/5)
        payload_ok = json.dumps(
            {
                "title": "리스 테스트",
                "body": "스테일 리스 복구 본문",
                "metadata": {"department": "인프라팀", "category": "OPS"},
            },
            ensure_ascii=False,
        )
        async with relay_pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    event_id, source_type, source_key, source_record_id, source_version,
                    op_type, routing_key, trace_id, payload_json, content_hash,
                    status, retry_count, max_retries, lock_token, locked_at
                )
                VALUES (
                    gen_random_uuid(), 'BOARD_POST', '10', 10, 1,
                    'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s,
                    'PUBLISHING', 0, 5, gen_random_uuid(), NOW() - INTERVAL '120 seconds'
                )
                RETURNING id, lock_token
                """,
                ("a" * 32, payload_ok, compute_content_hash("stale-1")),
            )
            stale_ok_id, stale_old_token = await cur.fetchone()

            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    event_id, source_type, source_key, source_record_id, source_version,
                    op_type, routing_key, trace_id, payload_json, content_hash,
                    status, retry_count, max_retries, lock_token, locked_at
                )
                VALUES (
                    gen_random_uuid(), 'BOARD_POST', '11', 11, 1,
                    'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s,
                    'PUBLISHING', 0, 5, gen_random_uuid(), NOW()
                )
                RETURNING id
                """,
                ("b" * 32, payload_ok, compute_content_hash("fresh-1")),
            )
            fresh_id = (await cur.fetchone())[0]

            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    event_id, source_type, source_key, source_record_id, source_version,
                    op_type, routing_key, trace_id, payload_json, content_hash,
                    status, retry_count, max_retries, lock_token, locked_at
                )
                VALUES (
                    gen_random_uuid(), 'BOARD_POST', '12', 12, 1,
                    'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s,
                    'PUBLISHING', 4, 5, gen_random_uuid(), NOW() - INTERVAL '120 seconds'
                )
                RETURNING id
                """,
                ("c" * 32, payload_ok, compute_content_hash("poison-1")),
            )
            poison_stale_id = (await cur.fetchone())[0]

        relay = OutboxRelay(
            session_factory=relay_sf,
            publisher=publisher,
            lease_timeout_sec=60,
            batch_size=10,
            heartbeat_path=None,
        )
        assert await relay.process_once() == 1  # Only stale_ok reclaimed & published

        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT status, retry_count, payload_json IS NULL, published_at IS NOT NULL, lock_token
                FROM ops.domain_outbox WHERE id = %s
                """,
                (stale_ok_id,),
            )
            row = await cur.fetchone()
            assert row == ("PUBLISHED", 1, True, True, None)
            assert stale_old_token is not None

            await cur.execute("SELECT status FROM ops.domain_outbox WHERE id = %s", (fresh_id,))
            assert (await cur.fetchone())[0] == "PUBLISHING"

            await cur.execute(
                "SELECT status, retry_count, last_error FROM ops.domain_outbox WHERE id = %s",
                (poison_stale_id,),
            )
            p_status, p_retries, p_err = await cur.fetchone()
            assert p_status == "DEAD_LETTER"
            assert p_retries == 5
            assert p_err and "Lease expired" in p_err

        # 2. Oversize (> 200 KiB UTF-8) outbox row -> immediate DEAD_LETTER without blocking valid sibling
        oversize_payload = json.dumps(
            {
                "title": "초대용량",
                "body": "가" * 70_000,  # ~210,000 UTF-8 bytes > 204,800 bytes
                "metadata": {"department": "총무팀", "category": "NOTICE"},
            },
            ensure_ascii=False,
        )
        async with relay_pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    event_id, source_type, source_key, source_record_id, source_version,
                    op_type, routing_key, trace_id, payload_json, content_hash, status
                )
                VALUES (
                    gen_random_uuid(), 'BOARD_POST', '13', 13, 1,
                    'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s, 'PENDING'
                )
                RETURNING id
                """,
                ("d" * 32, oversize_payload, compute_content_hash("oversize")),
            )
            oversize_id = (await cur.fetchone())[0]

            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    event_id, source_type, source_key, source_record_id, source_version,
                    op_type, routing_key, trace_id, payload_json, content_hash, status
                )
                VALUES (
                    gen_random_uuid(), 'BOARD_POST', '14', 14, 1,
                    'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s, 'PENDING'
                )
                RETURNING id
                """,
                ("e" * 32, payload_ok, compute_content_hash("valid-sibling")),
            )
            sibling_id = (await cur.fetchone())[0]

        assert await relay.process_once() == 2
        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT status, last_error FROM ops.domain_outbox WHERE id = %s", (oversize_id,))
            ov_status, ov_err = await cur.fetchone()
            assert ov_status == "DEAD_LETTER"
            assert ov_err and "204800" in ov_err

            await cur.execute(
                "SELECT status, payload_json IS NULL FROM ops.domain_outbox WHERE id = %s",
                (sibling_id,),
            )
            assert await cur.fetchone() == ("PUBLISHED", True)

        # 3. Mid-batch broker outage releases unstarted claimed rows immediately back to PENDING
        batch_ids: list[int] = []
        async with relay_pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            for idx in range(3):
                await cur.execute(
                    """
                    INSERT INTO ops.domain_outbox (
                        event_id, source_type, source_key, source_record_id, source_version,
                        op_type, routing_key, trace_id, payload_json, content_hash, status
                    )
                    VALUES (
                        gen_random_uuid(), 'BOARD_POST', %s, %s, 1,
                        'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s, 'PENDING'
                    )
                    RETURNING id
                    """,
                    (str(20 + idx), 20 + idx, "f" * 32, payload_ok, compute_content_hash(f"b-{idx}")),
                )
                batch_ids.append((await cur.fetchone())[0])

        class _FailingPublisher:
            async def connect(self) -> None:
                return None

            async def publish(self, _event: KnowledgeSyncEvent) -> None:
                raise ConnectionError("simulated rabbitmq disconnect")

            async def close(self) -> None:
                return None

        failing_relay = OutboxRelay(
            session_factory=relay_sf,
            publisher=_FailingPublisher(),
            batch_size=10,
            backoff_min_sec=1.0,
            backoff_max_sec=15.0,
            heartbeat_path=None,
        )
        assert await failing_relay.process_once() == 1
        assert failing_relay.last_batch_had_broker_error is True

        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, status, retry_count, lock_token, (next_retry_at > NOW()) AS backed_off
                FROM ops.domain_outbox
                WHERE id = ANY(%s)
                ORDER BY id ASC
                """,
                (batch_ids,),
            )
            rows = await cur.fetchall()
        # First row backed off with retry_count=1; remaining 2 unstarted rows released immediately to PENDING!
        assert rows[0] == (batch_ids[0], "PENDING", 1, None, True)
        assert rows[1][1:4] == ("PENDING", 0, None)
        assert rows[2][1:4] == ("PENDING", 0, None)

        # 4. Mid-batch stop() releases unstarted claimed rows to PENDING immediately
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        class _PausingPublisher:
            async def connect(self) -> None:
                return None

            async def publish(self, _event: KnowledgeSyncEvent) -> None:
                first_entered.set()
                await release_first.wait()

            async def close(self) -> None:
                return None

        # Make batch_ids[0] immediately eligible too (now 3 pending rows: batch_ids[0..2])
        async with relay_pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                "UPDATE ops.domain_outbox SET next_retry_at = NOW() - INTERVAL '1 second' WHERE id = %s",
                (batch_ids[0],),
            )

        draining_relay = OutboxRelay(
            session_factory=relay_sf,
            publisher=_PausingPublisher(),
            batch_size=10,
            poll_interval_sec=0.05,
            heartbeat_path=None,
        )
        draining_relay.start()
        await asyncio.wait_for(first_entered.wait(), timeout=3.0)
        stop_task = asyncio.create_task(draining_relay.stop(drain_timeout_sec=5.0))
        await asyncio.sleep(0.05)
        release_first.set()
        await asyncio.wait_for(stop_task, timeout=5.0)

        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT id, status, lock_token FROM ops.domain_outbox WHERE id = ANY(%s) ORDER BY id ASC",
                (batch_ids,),
            )
            drain_rows = await cur.fetchall()
        assert drain_rows[0] == (batch_ids[0], "PUBLISHED", None)
        assert drain_rows[1] == (batch_ids[1], "PENDING", None)
        assert drain_rows[2] == (batch_ids[2], "PENDING", None)
    finally:
        await publisher.close()
        await relay_engine.dispose()
        await relay_pool.close()


@pytest.mark.asyncio
async def test_rabbit_topology_declares_quorum_at_least_once_and_reject_publish(
    clean_rabbitmq_test_vhost: str,
) -> None:
    """Verify RabbitMQ 3.13 topology on live broker exposes all 5 Quorum queues with required DLX args."""
    parsed = urlparse(clean_rabbitmq_test_vhost)
    host = parsed.hostname or "localhost"
    user = parsed.username or os.environ.get("RABBITMQ_DEFAULT_USER", "ops_flow")
    password = parsed.password or os.environ.get("RABBITMQ_DEFAULT_PASS", "ops_flow_pass")
    parsed_vhost = quote(parsed.path.lstrip("/") or "ops_flow_test", safe="")
    mgmt_port = int(os.environ.get("RABBITMQ_MGMT_PORT", "15672"))
    mgmt_base = f"http://{host}:{mgmt_port}/api"

    async with httpx.AsyncClient(auth=(user, password), timeout=5.0) as client:
        ex_resp = await client.get(f"{mgmt_base}/exchanges/{parsed_vhost}/{EXCHANGE_KNOWLEDGE_EVENTS}")
        assert ex_resp.status_code == 200
        assert ex_resp.json()["type"] == "topic"
        assert ex_resp.json()["durable"] is True

        expected_queues = {
            QUEUE_DLQ: {"x-queue-type": "quorum"},
            QUEUE_UPSERT: {
                "x-queue-type": "quorum",
                "x-delivery-limit": 5,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": QUEUE_DLQ,
                "x-dead-letter-strategy": "at-least-once",
                "x-overflow": "reject-publish",
            },
            QUEUE_DELETE: {
                "x-queue-type": "quorum",
                "x-delivery-limit": 5,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": QUEUE_DLQ,
                "x-dead-letter-strategy": "at-least-once",
                "x-overflow": "reject-publish",
            },
            QUEUE_UPSERT_RETRY: {
                "x-queue-type": "quorum",
                "x-message-ttl": 30000,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": QUEUE_UPSERT,
                "x-dead-letter-strategy": "at-least-once",
                "x-overflow": "reject-publish",
            },
            QUEUE_DELETE_RETRY: {
                "x-queue-type": "quorum",
                "x-message-ttl": 10000,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": QUEUE_DELETE,
                "x-dead-letter-strategy": "at-least-once",
                "x-overflow": "reject-publish",
            },
        }
        for q_name, expected_args in expected_queues.items():
            q_resp = await client.get(f"{mgmt_base}/queues/{parsed_vhost}/{q_name}")
            assert q_resp.status_code == 200, f"Queue {q_name} missing from RabbitMQ"
            q_data = q_resp.json()
            assert q_data["durable"] is True
            assert q_data["type"] == "quorum"
            for arg_key, arg_val in expected_args.items():
                assert q_data["arguments"].get(arg_key) == arg_val, (
                    f"Queue {q_name} arg {arg_key}: expected {arg_val!r}, got {q_data['arguments'].get(arg_key)!r}"
                )


@pytest.mark.asyncio
async def test_concurrent_upsert_delete_race_multi_relay_skip_locked_trace_id_and_200kib_parity(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    """Verify advisory-lock serialization on concurrent UPSERT/DELETE, dual-relay SKIP LOCKED, X-Trace-Id, and 200KiB parity."""
    del migrated_test_db
    worker_pool = create_knowledge_pool(knowledge_test_db_dsn, min_size=2, max_size=6)
    relay_pool_a = create_ops_pool(ops_test_db_dsn, min_size=1, max_size=2)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=4)
    worker_sf = create_session_factory(worker_engine)
    relay_engine_a = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    relay_engine_b = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    relay_sf_a = create_session_factory(relay_engine_a)
    relay_sf_b = create_session_factory(relay_engine_b)
    await worker_pool.open(wait=True)
    await relay_pool_a.open(wait=True)

    try:
        # 1. Concurrent UPSERT + DELETE racing on the exact same source_key across multiple rounds
        observed_worker_traces: list[str | None] = []

        async def _capture_trace(_texts: list[str]) -> None:
            observed_worker_traces.append(trace_id_var.get())

        embeddings = FakeEmbeddings(delay_sec=0.03, on_embed_documents=_capture_trace)
        indexer = KnowledgeIndexer(session_factory=worker_sf, embeddings=embeddings, embed_max_concurrency=4)
        try:
            for round_idx in range(1, 6):
                key = f"race-{round_idx}"
                upsert_evt = KnowledgeSyncEvent(
                    source_type="BOARD_POST",
                    source_key=key,
                    source_record_id=1000 + round_idx,
                    source_version=1,
                    op_type="UPSERT",
                    op_rank=0,
                    content_hash=compute_content_hash(f"race body {round_idx}"),
                    trace_id=f"{round_idx:032x}",
                    payload=EventPayload(
                        title=f"동시 경합 {round_idx}",
                        body=f"동시 경합 본문 {round_idx}",
                        metadata=EventMetadata(department="총무팀", category="NOTICE"),
                    ),
                )
                delete_evt = KnowledgeSyncEvent(
                    source_type="BOARD_POST",
                    source_key=key,
                    source_record_id=1000 + round_idx,
                    source_version=1,
                    op_type="DELETE",
                    op_rank=1,
                    content_hash=None,
                    trace_id=f"{round_idx + 100:032x}",
                    payload=None,
                )
                await asyncio.gather(
                    indexer.handle_event(upsert_evt, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0)),
                    indexer.handle_event(delete_evt, DeliveryContext(queue_name=QUEUE_DELETE, retry_count=0)),
                )

            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM knowledge.rag_chunks
                    WHERE source_key LIKE 'race-%' AND is_active = TRUE
                    """
                )
                assert (await cur.fetchone())[0] == 0
                await cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM knowledge.source_sync_state
                    WHERE source_key LIKE 'race-%'
                      AND last_source_version = 1
                      AND last_op_rank = 1
                      AND last_content_hash IS NULL
                      AND last_status = 'SYNCED'
                    """
                )
                assert (await cur.fetchone())[0] == 5
        finally:
            indexer.close()

        # 2. Two concurrent OutboxRelay instances claiming 30 rows -> FOR UPDATE SKIP LOCKED zero duplicates
        published_ids: list[uuid.UUID] = []
        pub_lock = asyncio.Lock()

        class _RecordingPublisher:
            async def connect(self) -> None:
                return None

            async def publish(self, event: KnowledgeSyncEvent) -> None:
                await asyncio.sleep(0.005)
                async with pub_lock:
                    published_ids.append(event.event_id)

            async def close(self) -> None:
                return None

        payload_json = json.dumps(
            {
                "title": "동시 릴레이",
                "body": "중복 발행 금지 검증",
                "metadata": {"department": "인프라팀", "category": "OPS"},
            },
            ensure_ascii=False,
        )
        expected_ids: set[uuid.UUID] = set()
        async with relay_pool_a.connection() as conn, conn.transaction(), conn.cursor() as cur:
            for idx in range(30):
                eid = uuid.uuid4()
                expected_ids.add(eid)
                await cur.execute(
                    """
                    INSERT INTO ops.domain_outbox (
                        event_id, source_type, source_key, source_record_id, source_version,
                        op_type, routing_key, trace_id, payload_json, content_hash, status
                    )
                    VALUES (
                        %s, 'BOARD_POST', %s, %s, 1,
                        'UPSERT', 'ops.knowledge.upsert', %s, %s::jsonb, %s, 'PENDING'
                    )
                    """,
                    (eid, str(500 + idx), 500 + idx, f"{idx + 1:032x}", payload_json, compute_content_hash(f"r{idx}")),
                )

        rec_pub = _RecordingPublisher()
        relay_a = OutboxRelay(session_factory=relay_sf_a, publisher=rec_pub, batch_size=5, heartbeat_path=None)
        relay_b = OutboxRelay(session_factory=relay_sf_b, publisher=rec_pub, batch_size=5, heartbeat_path=None)
        count_a, count_b = await asyncio.gather(relay_a.drain_until_empty(), relay_b.drain_until_empty())
        assert count_a + count_b == 30
        assert len(published_ids) == 30
        assert set(published_ids) == expected_ids

        # 3. End-to-end X-Trace-Id propagation + near-exact 200 KiB API->OutboxRelay byte parity
        propagated_trace = "deadbeef0123456789abcdef01234567"
        worker_seen_traces: list[str | None] = []

        async def _record_worker_trace(_texts: list[str]) -> None:
            worker_seen_traces.append(trace_id_var.get())

        retrieval_app = create_retrieval_app(
            settings=make_retrieval_settings(knowledge_test_db_dsn, allow_eval_search_mode=True),
            embeddings=FakeEmbeddings(),
            reranker=FakeReranker(),
            open_db_pool=True,
        )
        rmq_pub = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
        rmq_consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
        trace_indexer = KnowledgeIndexer(
            session_factory=worker_sf,
            embeddings=FakeEmbeddings(on_embed_documents=_record_worker_trace),
        )
        await rmq_pub.connect()
        try:
            await rmq_consumer.start(QUEUE_UPSERT, trace_indexer.handle_event, prefetch_count=1)
            async with retrieval_app.router.lifespan_context(retrieval_app):
                ret_http = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=retrieval_app),
                    base_url="http://retrieval-test",
                )
                ret_client = RetrievalClient(
                    base_url="http://retrieval-test",
                    internal_api_token=INTERNAL_TOKEN,
                    http_client=ret_http,
                )
                ops_app = create_app(
                    settings=make_ops_settings(ops_test_db_dsn),
                    retrieval_client=ret_client,
                    open_db_pool=True,
                    open_redis=False,
                )
                try:
                    async with ops_app.router.lifespan_context(ops_app):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=ops_app),
                            base_url="http://ops-test",
                        ) as ops_client:
                            # Build a policy whose serialized KnowledgeSyncEvent is within a few bytes of 204,800 B.
                            probe_event = KnowledgeSyncEvent(
                                source_type="POLICY_DOC",
                                source_key="POL-EXACT200K",
                                source_record_id=1,
                                source_version=1,
                                op_type="UPSERT",
                                op_rank=0,
                                content_hash=compute_content_hash("x"),
                                trace_id=propagated_trace,
                                payload=EventPayload(
                                    title="경계 규정",
                                    body="",
                                    metadata=EventMetadata(doc_code="POL-EXACT200K", effective_date="2026-12-16"),
                                ),
                            )
                            overhead = len(serialize_event_checked(probe_event))
                            # Leave 2 bytes for record_id digit differences -> right at 200 KiB cap.
                            body_bytes = MAX_EVENT_PAYLOAD_BYTES - overhead - 2
                            near_cap_body = ("가" * (body_bytes // 3)) + ("a" * (body_bytes % 3))

                            create_r = await ops_client.post(
                                "/api/v1/policies",
                                json={
                                    "doc_code": "POL-EXACT200K",
                                    "title": "경계 규정",
                                    "content_md": near_cap_body,
                                    "effective_date": "2026-12-16",
                                },
                                headers={**ADMIN_HEADERS, "X-Trace-Id": propagated_trace},
                            )
                            assert create_r.status_code == 201
                            assert create_r.headers["x-trace-id"] == propagated_trace

                            # Relay must publish cleanly (NOT dead-letter due to timestamp format drift!)
                            rmq_relay = OutboxRelay(
                                session_factory=relay_sf_a,
                                publisher=rmq_pub,
                                batch_size=10,
                                heartbeat_path=None,
                            )
                            assert await rmq_relay.drain_until_empty() == 1

                            async def _exact_200k_synced() -> bool:
                                async with worker_pool.connection() as conn, conn.cursor() as cur:
                                    await cur.execute(
                                        """
                                        SELECT last_status FROM knowledge.source_sync_state
                                        WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-EXACT200K'
                                        """
                                    )
                                    row = await cur.fetchone()
                                    return row == ("SYNCED",)

                            await wait_until(_exact_200k_synced, timeout_sec=5.0, description="200KiB policy synced")
                            # Confirm 32-row chunked batch UPSERT populated > 32 chunks and DB-generated tsv_content
                            async with worker_pool.connection() as conn, conn.cursor() as cur:
                                await cur.execute(
                                    """
                                    SELECT COUNT(*), COUNT(tsv_content)
                                    FROM knowledge.rag_chunks
                                    WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-EXACT200K' AND is_active = TRUE
                                    """
                                )
                                total_chunks, tsv_chunks = await cur.fetchone()
                                assert total_chunks > 32
                                assert tsv_chunks == total_chunks
                            assert propagated_trace in worker_seen_traces

                            # Verify X-Trace-Id propagates through BFF -> RetrievalClient -> retrieval-service
                            bff_r = await ops_client.get(
                                "/api/v1/rag/sync-status",
                                headers={"X-Trace-Id": propagated_trace},
                            )
                            assert bff_r.status_code == 200
                            assert bff_r.headers["x-trace-id"] == propagated_trace
                finally:
                    await ret_http.aclose()
        finally:
            await rmq_consumer.stop()
            trace_indexer.close()
            await rmq_pub.close()
    finally:
        await worker_engine.dispose()
        await relay_engine_a.dispose()
        await relay_engine_b.dispose()
        await worker_pool.close()
        await relay_pool_a.close()


@pytest.mark.asyncio
async def test_broker_native_delivery_limit_dlx_and_delete_retry_ttl_redelivery(
    clean_rabbitmq_test_vhost: str,
) -> None:
    """Verify RabbitMQ Quorum Queue native x-delivery-limit=5 -> DLQ and 10s TTL delete.retry -> delete."""
    conn = await aio_pika.connect_robust(clean_rabbitmq_test_vhost, timeout=5.0)
    try:
        ch = await conn.channel(publisher_confirms=True, on_return_raises=True)
        topo = await declare_knowledge_topology(ch)

        # 1. Native Quorum Queue x-delivery-limit=5 (simulating 6 worker crash/requeues -> automatic DLX to DLQ)
        crash_mid = str(uuid.uuid4())
        await topo["exchange"].publish(
            aio_pika.Message(
                body=b'{"probe":"delivery-limit"}',
                message_id=crash_mid,
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                headers={"x-trace-id": "a" * 32, "x-retry-count": 0, "x-source-queue": QUEUE_UPSERT},
            ),
            routing_key="ops.knowledge.upsert",
            mandatory=True,
        )
        nack_count = 0
        for _ in range(8):
            msg = await topo[QUEUE_UPSERT].get(fail=False)
            if msg is None:
                await asyncio.sleep(0.1)
                msg = await topo[QUEUE_UPSERT].get(fail=False)
            if msg is None:
                break
            nack_count += 1
            await msg.nack(requeue=True)
            await asyncio.sleep(0.05)

        assert nack_count == 6  # 1 initial delivery + 5 redeliveries (x-delivery-limit=5)
        dlq_msg = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DLQ, timeout_sec=5.0)
        assert dlq_msg.message_id == crash_mid
        assert dlq_msg.headers.get("x-last-death-reason") == "delivery_limit"

        # 2. Fixed 10s TTL on rag.index.delete.retry -> automatic DLX back to rag.index.delete
        ttl_mid = str(uuid.uuid4())
        t0 = time.monotonic()
        await ch.default_exchange.publish(
            aio_pika.Message(
                body=b'{"probe":"delete-ttl-retry"}',
                message_id=ttl_mid,
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                headers={"x-trace-id": "b" * 32, "x-retry-count": 1, "x-source-queue": QUEUE_DELETE},
            ),
            routing_key=QUEUE_DELETE_RETRY,
            mandatory=True,
        )
        returned = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DELETE, timeout_sec=15.0)
        elapsed = time.monotonic() - t0
        assert 9.0 <= elapsed <= 15.0
        assert returned.message_id == ttl_mid
        assert returned.headers.get("x-retry-count") == 1
        assert returned.headers.get("x-source-queue") == QUEUE_DELETE
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_relay_daemon_startup_retry_signal_race_bounded_drain_and_worker_prod_guard(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    tmp_path: Path,
) -> None:
    """Verify outbox-relay startup connect retry before heartbeat, SIGTERM race/drain bounds, and worker prod guard."""
    del migrated_test_db

    # 1. rag-worker APP_ENV=production rejects blank / dev- LITELLM_MASTER_KEY
    for bad_key in ("", "   ", "dev-litellm-master-key"):
        with pytest.raises(RuntimeError):
            validate_worker_settings(
                KnowledgeWorkerSettings(
                    app_env="production",
                    litellm_master_key=bad_key,
                )
            )
    validate_worker_settings(
        KnowledgeWorkerSettings(
            app_env="production",
            litellm_master_key="prod-strong-secret",
            knowledge_db_dsn="postgresql://knowledge_rw:StrongKnowPass99@db.prod.internal:5432/ops_flow",
            rabbitmq_url="amqps://ops_flow:StrongMqPass99@mq.prod.internal:5671/ops_flow",
        )
    )

    # 2. run_relay retries initial connect without writing heartbeat until broker connects
    hb_file = tmp_path / "relay.heartbeat"
    connect_attempts = 0
    connected_evt = asyncio.Event()

    class _FlakyStartupPublisher:
        async def connect(self) -> None:
            nonlocal connect_attempts
            connect_attempts += 1
            if connect_attempts < 2:
                assert not hb_file.exists(), "Heartbeat must NOT exist before initial broker connect succeeds"
                raise ConnectionError("broker still starting")
            connected_evt.set()

        async def publish(self, _event: KnowledgeSyncEvent) -> None:
            return None

        async def close(self) -> None:
            return None

    stop_evt = asyncio.Event()
    settings = RelaySettings(
        ops_db_dsn=ops_test_db_dsn,
        poll_interval_sec=0.05,
        backoff_min_sec=0.05,
        backoff_max_sec=0.2,
        heartbeat_path=str(hb_file),
    )
    task = asyncio.create_task(
        run_relay(settings, publisher=_FlakyStartupPublisher(), shutdown_event=stop_evt, drain_timeout_sec=1.0)
    )
    await asyncio.wait_for(connected_evt.wait(), timeout=3.0)
    await wait_until(lambda: asyncio.sleep(0, result=hb_file.exists()), timeout_sec=2.0, description="relay heartbeat")
    stop_evt.set()
    await asyncio.wait_for(task, timeout=3.0)
    assert connect_attempts == 2

    # 3. SIGTERM arriving BEFORE/DURING startup connect exits cleanly without writing heartbeat
    hb_prestop = tmp_path / "relay_prestop.heartbeat"
    prestop_evt = asyncio.Event()
    prestop_evt.set()

    class _NeverConnectPublisher:
        async def connect(self) -> None:
            raise AssertionError("connect must not run if shutdown_event is already set")

        async def publish(self, _event: KnowledgeSyncEvent) -> None:
            return None

        async def close(self) -> None:
            return None

    await asyncio.wait_for(
        run_relay(
            RelaySettings(ops_db_dsn=ops_test_db_dsn, heartbeat_path=str(hb_prestop)),
            publisher=_NeverConnectPublisher(),
            shutdown_event=prestop_evt,
            drain_timeout_sec=1.0,
        ),
        timeout=3.0,
    )
    assert not hb_prestop.exists()

    # 4. Bounded drain timeout cancels hung publish() cleanly instead of hanging until SIGKILL
    hb_drain = tmp_path / "relay_drain.heartbeat"
    publish_started = asyncio.Event()

    async with create_ops_pool(ops_test_db_dsn, min_size=1, max_size=2) as pool:
        async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    event_id, source_type, source_key, source_record_id, source_version,
                    op_type, routing_key, trace_id, payload_json, content_hash, status
                )
                VALUES (
                    gen_random_uuid(), 'BOARD_POST', '999', 999, 1,
                    'DELETE', 'ops.knowledge.delete', %s, NULL, NULL, 'PENDING'
                )
                """,
                ("9" * 32,),
            )

    class _HangingPublisher:
        async def connect(self) -> None:
            return None

        async def publish(self, _event: KnowledgeSyncEvent) -> None:
            publish_started.set()
            await asyncio.sleep(60.0)

        async def close(self) -> None:
            return None

    drain_stop = asyncio.Event()
    drain_task = asyncio.create_task(
        run_relay(
            RelaySettings(
                ops_db_dsn=ops_test_db_dsn,
                poll_interval_sec=0.05,
                heartbeat_path=str(hb_drain),
            ),
            publisher=_HangingPublisher(),
            shutdown_event=drain_stop,
            drain_timeout_sec=0.3,
        )
    )
    await asyncio.wait_for(publish_started.wait(), timeout=3.0)
    t0 = time.monotonic()
    drain_stop.set()
    await asyncio.wait_for(drain_task, timeout=2.0)
    assert (time.monotonic() - t0) < 1.5


@pytest.mark.asyncio
async def test_indexer_persists_per_chunk_hash_and_document_hash_separately(
    migrated_test_db: None,
    knowledge_test_db_dsn: str,
) -> None:
    """Verify knowledge.rag_chunks.content_hash stores chunk-level SHA-256 while source_sync_state stores doc_hash."""
    del migrated_test_db
    multi_section_md = (
        "# 사내 멀티청크 규정 (POL-HASH)\n\n"
        "## 제1조 (총칙)\n"
        + "\n".join(f"{i}항: 첫 번째 조항의 {i}번 상세 규정 문구입니다." for i in range(1, 12))
        + "\n\n## 제2조 (정산 기준)\n"
        + "\n".join(f"{i}항: 두 번째 조항의 {i}번 별도 정산 기준 문구입니다." for i in range(1, 12))
    )
    doc_hash = compute_content_hash(multi_section_md)
    event = KnowledgeSyncEvent(
        source_type="POLICY_DOC",
        source_key="POL-HASH",
        source_record_id=777,
        source_version=1,
        op_type="UPSERT",
        op_rank=0,
        content_hash=doc_hash,
        trace_id="a" * 32,
        payload=EventPayload(
            title="사내 멀티청크 규정",
            body=multi_section_md,
            metadata=EventMetadata(doc_code="POL-HASH", effective_date="2026-12-21"),
        ),
    )

    pool = create_knowledge_pool(knowledge_test_db_dsn, min_size=1, max_size=2)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=2)
    await pool.open(wait=True)
    indexer = KnowledgeIndexer(
        session_factory=create_session_factory(worker_engine),
        embeddings=FakeEmbeddings(),
        max_chunk_chars=300,
        chunk_overlap=40,
    )
    try:
        await indexer.handle_event(event, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT chunk_index, content, content_hash
                FROM knowledge.rag_chunks
                WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-HASH' AND is_active = TRUE
                ORDER BY chunk_index ASC
                """
            )
            chunk_rows = await cur.fetchall()
            await cur.execute(
                """
                SELECT last_content_hash
                FROM knowledge.source_sync_state
                WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-HASH'
                """
            )
            sync_row = await cur.fetchone()

        assert len(chunk_rows) >= 2
        assert sync_row == (doc_hash,)
        chunk_hashes = [row[2] for row in chunk_rows]
        assert len(set(chunk_hashes)) == len(chunk_rows), "Distinct chunks must have distinct per-chunk hashes"
        for _idx, content, stored_hash in chunk_rows:
            assert stored_hash == compute_content_hash(content)
            assert stored_hash != doc_hash
    finally:
        indexer.close()
        await worker_engine.dispose()
        await pool.close()
