from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from uuid import UUID

import aio_pika
import httpx
import pytest

from knowledge_api.main import create_retrieval_app
from knowledge_common.config import KnowledgeWorkerSettings, validate_worker_settings
from knowledge_common.ml_client import MLServiceUnavailableError
from knowledge_index_worker.service import KnowledgeIndexer
from ops_api.infra.retrieval_client import RetrievalClient
from ops_api.main import create_app
from ops_api.rag.repository import get_ops_outbox_summary
from ops_common.config import RelaySettings
from ops_outbox_publisher.main import run_relay
from ops_outbox_publisher.service import OutboxRelay
from shared.broker.protocol import (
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
    NonRetryableConsumerError,
    RetryableConsumerError,
)
from shared.broker.rabbitmq import RabbitMQEventConsumer, RabbitMQEventPublisher, declare_knowledge_topology
from shared.contracts.content import compute_content_hash
from shared.contracts.events import (
    MAX_EVENT_PAYLOAD_BYTES,
    EventMetadata,
    EventPayload,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from shared.contracts.ids import new_uuidv7
from shared.db.pool import create_knowledge_pool, create_ops_pool
from shared.db.sqlalchemy import create_async_pg_engine, create_session_factory
from shared.runtime.logging import trace_id_var
from tests.helpers import FakeEmbeddings, FakeReranker
from tests.integration.helpers import (
    INTERNAL_TOKEN,
    OPERATOR_HEADERS,
    get_queue_one_message,
    make_ops_settings,
    make_retrieval_settings,
    seed_standard_identities,
    wait_until,
)


def _board_event(
    key: str,
    *,
    version: int = 1,
    op_type: str = "UPSERT",
    title: str = "제목",
    body: str = "본문",
    dept_code: str = "GA",
    department_name: str | None = "총무팀",
    category: str | None = "NOTICE",
    trace_id: str = "a" * 32,
) -> KnowledgeSyncEvent:
    return KnowledgeSyncEvent(
        source_type="BOARD_POST",
        source_key=key,
        source_version=version,
        op_type=op_type,  # type: ignore[arg-type]
        op_rank=1 if op_type == "DELETE" else 0,
        content_hash=None if op_type == "DELETE" else compute_content_hash(body),
        trace_id=trace_id,
        payload=None
        if op_type == "DELETE"
        else EventPayload(
            title=title,
            body=body,
            metadata=EventMetadata(
                dept_code=dept_code,
                department_name=department_name,
                category=category,
            ),
        ),
    )


def _policy_event(
    doc_code: str,
    *,
    version: int = 1,
    op_type: str = "UPSERT",
    title: str = "규정",
    body: str = "# 규정",
    trace_id: str = "d" * 32,
) -> KnowledgeSyncEvent:
    return KnowledgeSyncEvent(
        source_type="POLICY_DOC",
        source_key=doc_code,
        source_version=version,
        op_type=op_type,  # type: ignore[arg-type]
        op_rank=1 if op_type == "DELETE" else 0,
        content_hash=None if op_type == "DELETE" else compute_content_hash(body),
        trace_id=trace_id,
        payload=None
        if op_type == "DELETE"
        else EventPayload(
            title=title,
            body=body,
            metadata=EventMetadata(doc_code=doc_code, effective_date="2026-12-16"),
        ),
    )


async def _insert_outbox_row(
    pool: Any,
    *,
    source_key: str,
    op_type: str = "UPSERT",
    payload_json: str | None = None,
    content_hash: str | None = None,
    status: str = "PENDING",
    retry_count: int = 0,
    max_retries: int = 5,
    available_at_sql: str | None = None,
    trace_id: str = "a" * 32,
) -> tuple[UUID, Any]:
    outbox_id = new_uuidv7()
    lock_token_sql = "gen_random_uuid()" if status == "PUBLISHING" else "NULL"
    avail_expr = (
        available_at_sql
        if available_at_sql
        else ("NOW() + INTERVAL '60 seconds'" if status == "PUBLISHING" else "NOW()")
    )
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            f"""
            INSERT INTO ops.domain_outbox (
                id, source_type, source_key, source_version,
                op_type, trace_id, payload_json, content_hash,
                status, retry_count, max_retries, lock_token, available_at
            )
            VALUES (
                %s, 'BOARD_POST', %s, 1,
                %s, %s, %s::jsonb, %s,
                %s, %s, %s, {lock_token_sql}, {avail_expr}
            )
            RETURNING id, lock_token
            """,
            (
                outbox_id,
                source_key,
                op_type,
                trace_id,
                payload_json,
                content_hash,
                status,
                retry_count,
                max_retries,
            ),
        )
        row = await cur.fetchone()
        return UUID(str(row[0])), row[1]


@pytest.mark.asyncio
async def test_delete_queue_bypasses_heavy_upsert_backlog_within_5s(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    await seed_standard_identities(ops_test_db_dsn)
    embed_gate = asyncio.Event()
    embed_gate.set()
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
    ops_app = create_app(settings=make_ops_settings(ops_test_db_dsn), open_db_pool=True, open_redis=False)

    try:
        await upsert_consumer.start(QUEUE_UPSERT, indexer.handle_event, prefetch_count=1)
        await delete_consumer.start(QUEUE_DELETE, indexer.handle_event, prefetch_count=8)
        relay.start()
        async with ops_app.router.lifespan_context(ops_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ops_app), base_url="http://ops-test"
            ) as client:
                post_resp = await client.post(
                    "/api/v1/posts",
                    json={
                        "title": "긴급 삭제 공지",
                        "content": "즉시 삭제 대상",
                        "category": "NOTICE",
                        "dept_code": "GA",
                    },
                    headers=OPERATOR_HEADERS,
                )
                assert post_resp.status_code == 201
                target_post_id = post_resp.json()["id"]
                assert (
                    await client.post(
                        "/api/v1/policies",
                        json={"doc_code": "POL-FASTDEL", "title": "긴급 규정", "content_md": "# 제1조\n삭제 대상"},
                        headers=OPERATOR_HEADERS,
                    )
                ).status_code == 201

                async def _both_indexed() -> bool:
                    async with worker_pool.connection() as conn, conn.cursor() as cur:
                        await cur.execute(
                            """
                            SELECT COUNT(*)
                            FROM knowledge.rag_chunks AS c
                            JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
                            WHERE (d.source_type = 'BOARD_POST' AND d.source_key = %s)
                               OR (d.source_type = 'POLICY_DOC' AND d.source_key = 'POL-FASTDEL')
                            """,
                            (str(target_post_id),),
                        )
                        return (await cur.fetchone())[0] >= 2

                await wait_until(_both_indexed, timeout_sec=5.0, description="initial docs indexed")
                embed_gate.clear()
                for idx in range(12):
                    assert (
                        await client.post(
                            "/api/v1/posts",
                            json={
                                "title": f"대량백로그 {idx}",
                                "content": f"대량백로그 본문 {idx} " + ("내용 " * 20),
                                "category": "OPS",
                                "dept_code": "GA",
                            },
                            headers=OPERATOR_HEADERS,
                        )
                    ).status_code == 201

                async def _upsert_stalled() -> bool:
                    async with relay_pool.connection() as conn, conn.cursor() as cur:
                        await cur.execute("SELECT COUNT(*) FROM ops.domain_outbox WHERE status = 'PUBLISHED'")
                        return (await cur.fetchone())[0] >= 14

                await wait_until(_upsert_stalled, timeout_sec=5.0, description="backlog UPSERTs published")
                t0 = time.perf_counter()
                assert (
                    await client.delete(f"/api/v1/posts/{target_post_id}", headers=OPERATOR_HEADERS)
                ).status_code == 204
                assert (
                    await client.delete("/api/v1/policies/POL-FASTDEL", headers=OPERATOR_HEADERS)
                ).status_code == 204

                async def _both_deleted() -> bool:
                    async with worker_pool.connection() as conn, conn.cursor() as cur:
                        await cur.execute(
                            """
                            SELECT COUNT(*)
                            FROM knowledge.rag_chunks AS c
                            JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
                            WHERE (d.source_type = 'BOARD_POST' AND d.source_key = %s)
                               OR (d.source_type = 'POLICY_DOC' AND d.source_key = 'POL-FASTDEL')
                            """,
                            (str(target_post_id),),
                        )
                        chunk_cnt = (await cur.fetchone())[0]
                        await cur.execute(
                            """
                            SELECT COUNT(*)
                            FROM knowledge.source_documents
                            WHERE serving_status = 'DELETED'
                              AND serving_op_rank = 1
                              AND serving_content_hash IS NULL
                              AND raw_body IS NULL
                              AND ((source_type = 'BOARD_POST' AND source_key = %s)
                                OR (source_type = 'POLICY_DOC' AND source_key = 'POL-FASTDEL'))
                            """,
                            (str(target_post_id),),
                        )
                        return chunk_cnt == 0 and (await cur.fetchone())[0] == 2

                await wait_until(_both_deleted, timeout_sec=5.0, description="DELETE bypasses stalled UPSERT")
                assert (time.perf_counter() - t0) < 5.0
                assert not embed_gate.is_set() and not blocked_upsert_entered.is_set()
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
async def test_monotonic_ordering_tombstone_retry_dlq_two_axis_state_and_microbatch_shutdown(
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
        # 0. Missing department_name or category on BOARD_POST UPSERT fails closed as INVALID_EVENT_PAYLOAD
        with pytest.raises(NonRetryableConsumerError) as bad_exc:
            await indexer.handle_event(
                _board_event("missing-dept", department_name=None, body="부서 누락"),
                DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
            )
        assert bad_exc.value.error_code == "invalid_event_payload"

        with pytest.raises(NonRetryableConsumerError) as bad_cat_exc:
            await indexer.handle_event(
                _board_event("missing-cat", category="   ", body="카테고리 누락"),
                DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
            )
        assert bad_cat_exc.value.error_code == "invalid_event_payload"

        # 1. Reverse-order UPSERT (v2 -> stale v1 blocked pre-embed) & Delete Tombstone (2,1) blocks (2,0)
        v2_evt = _board_event("100", version=2, body="최신 v2 본문입니다.")
        await indexer.handle_event(v2_evt, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        calls_v2 = embeddings.embed_documents_calls
        assert calls_v2 == 1
        # Verify raw_body stores pure event.payload.body (not canonical header)
        async with worker_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT raw_body, serving_status, serving_version FROM knowledge.source_documents WHERE source_key = '100'"
            )
            assert await cur.fetchone() == ("최신 v2 본문입니다.", "ACTIVE", 2)

        await indexer.handle_event(
            _board_event("100", version=1, body="구버전 v1"),
            DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
        )
        await indexer.handle_event(
            _board_event("100", version=2, op_type="DELETE"),
            DeliveryContext(queue_name=QUEUE_DELETE, retry_count=0),
        )
        await indexer.handle_event(v2_evt, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
        assert embeddings.embed_documents_calls == calls_v2
        async with worker_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT raw_body, serving_status, serving_version, serving_op_rank FROM knowledge.source_documents WHERE source_key = '100'"
            )
            assert await cur.fetchone() == (None, "DELETED", 2, 1)
            await cur.execute(
                """
                SELECT COUNT(*)
                FROM knowledge.rag_chunks AS c
                JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
                WHERE d.source_key = '100'
                """
            )
            assert (await cur.fetchone())[0] == 0

        # 2. Out-of-order DELETE before UPSERT creates tombstone; delayed UPSERT does NOT resurrect
        await indexer.handle_event(
            _policy_event("POL-EARLY-DEL", op_type="DELETE"),
            DeliveryContext(queue_name=QUEUE_DELETE, retry_count=0),
        )
        await indexer.handle_event(
            _policy_event("POL-EARLY-DEL", body="# 부활 금지"),
            DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
        )
        assert embeddings.embed_documents_calls == calls_v2
        async with worker_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT serving_status, serving_version, serving_op_rank, serving_content_hash,
                       raw_body, last_attempt_status
                FROM knowledge.source_documents
                WHERE source_key = 'POL-EARLY-DEL'
                """
            )
            assert await cur.fetchone() == ("DELETED", 1, 1, None, None, "SYNCED")

        # 3. Initial failure (serving=NONE/0, attempt=1/FAILED) + recovery + v1 serving during v2 failure +
        #    delayed v2 success preserves v3 DEAD_LETTER + duplicate failure does NOT downgrade DEAD_LETTER -> FAILED
        flaky_emb = FakeEmbeddings(fail_with=MLServiceUnavailableError("infinity down"))
        flaky_indexer = KnowledgeIndexer(session_factory=worker_sf, embeddings=flaky_emb)
        consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
        publisher = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
        await publisher.connect()
        try:
            await consumer.start(QUEUE_UPSERT, flaky_indexer.handle_event, prefetch_count=1)
            first_evt = _board_event("200", body="최초 실패 재시도 테스트", trace_id="f" * 32)
            await publisher.publish(first_evt)
            retry_msg = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_UPSERT_RETRY, timeout_sec=5.0)
            assert (
                retry_msg.headers["x-retry-count"] == 1
                and retry_msg.headers["x-error-code"] == "ml_service_unavailable"
            )

            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT serving_status, serving_version, serving_op_rank,
                           last_attempt_version, last_attempt_status, retry_count
                    FROM knowledge.source_documents
                    WHERE source_key = '200'
                    """
                )
                assert await cur.fetchone() == ("NONE", 0, 0, 1, "FAILED", 1)

            flaky_emb.fail_with = None
            await publisher.publish(first_evt)

            async def _recovered() -> bool:
                async with worker_pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        """
                        SELECT serving_status, serving_version, last_attempt_status, retry_count
                        FROM knowledge.source_documents
                        WHERE source_key = '200'
                        """
                    )
                    return await cur.fetchone() == ("ACTIVE", 1, "SYNCED", 0)

            await wait_until(_recovered, timeout_sec=5.0, description="initial failure recovery synced")

            # v1 is ACTIVE; v3 hits DEAD_LETTER -> serving stays v1 ACTIVE while attempt becomes v3 DEAD_LETTER
            flaky_emb.fail_with = MLServiceUnavailableError("permanent outage")
            dlq_v3_evt = _board_event("200", version=3, body="DLQ v3", trace_id="1" * 32)
            raw_conn = await aio_pika.connect_robust(clean_rabbitmq_test_vhost, timeout=5.0)
            try:
                raw_ch = await raw_conn.channel(publisher_confirms=True, on_return_raises=True)
                ex = (await declare_knowledge_topology(raw_ch))["exchange"]
                await ex.publish(
                    aio_pika.Message(
                        body=serialize_event_checked(dlq_v3_evt),
                        message_id=str(dlq_v3_evt.event_id),
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        headers={"x-trace-id": dlq_v3_evt.trace_id, "x-retry-count": 4, "x-source-queue": QUEUE_UPSERT},
                    ),
                    routing_key=dlq_v3_evt.routing_key,
                    mandatory=True,
                )
                await ex.publish(
                    aio_pika.Message(
                        body=b"{bad",
                        message_id=str(uuid.uuid4()),
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                        headers={"x-trace-id": "2" * 32, "x-retry-count": 0, "x-source-queue": QUEUE_UPSERT},
                    ),
                    routing_key="ops.knowledge.upsert",
                    mandatory=True,
                )
            finally:
                await raw_conn.close()

            dlq_codes = {
                (await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DLQ, timeout_sec=5.0)).headers.get(
                    "x-error-code"
                ),
                (await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DLQ, timeout_sec=5.0)).headers.get(
                    "x-error-code"
                ),
            }
            assert dlq_codes == {"ml_service_unavailable", "invalid_event_payload"}
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT serving_status, serving_version, raw_body,
                           last_attempt_version, last_attempt_status, retry_count
                    FROM knowledge.source_documents
                    WHERE source_key = '200'
                    """
                )
                assert await cur.fetchone() == ("ACTIVE", 1, "최초 실패 재시도 테스트", 3, "DEAD_LETTER", 5)

            # Duplicate lower-retry FAILED delivery for same v3 MUST NOT downgrade DEAD_LETTER -> FAILED or lower retry_count
            with pytest.raises(RetryableConsumerError):
                await flaky_indexer.handle_event(
                    dlq_v3_evt,
                    DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=1),
                )
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT last_attempt_version, last_attempt_status, retry_count FROM knowledge.source_documents WHERE source_key = '200'"
                )
                assert await cur.fetchone() == (3, "DEAD_LETTER", 5)

            # Delayed v2 succeeds -> serving advances to v2, BUT v3 DEAD_LETTER in last_attempt_* is PRESERVED!
            flaky_emb.fail_with = None
            delayed_v2 = _board_event("200", version=2, body="지연 v2 본문")
            await flaky_indexer.handle_event(delayed_v2, DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0))
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT serving_status, serving_version, raw_body,
                           last_attempt_version, last_attempt_status, retry_count
                    FROM knowledge.source_documents
                    WHERE source_key = '200'
                    """
                )
                assert await cur.fetchone() == ("ACTIVE", 2, "지연 v2 본문", 3, "DEAD_LETTER", 5)

            # 4. Micro-batch shutdown requeue
            await consumer.stop()
            shutdown_evt = asyncio.Event()
            batch_counter = 0

            async def _stop_after_first(_texts: list[str]) -> None:
                nonlocal batch_counter
                batch_counter += 1
                if batch_counter == 1:
                    shutdown_evt.set()

            sd_indexer = KnowledgeIndexer(
                session_factory=worker_sf,
                embeddings=FakeEmbeddings(on_embed_documents=_stop_after_first),
                embed_batch_size=2,
                max_chunk_chars=120,
                chunk_overlap=20,
                shutdown_event=shutdown_evt,
            )
            rq_consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
            try:
                await rq_consumer.start(QUEUE_UPSERT, sd_indexer.handle_event, prefetch_count=1)
                long_body = "\n".join(f"## 제{i}조\n배치 경계 종료 테스트 문장 {i}." for i in range(1, 6))
                mb_evt = _policy_event("POL-MICROBATCH", body=long_body, trace_id="3" * 32)
                await publisher.publish(mb_evt)
                await asyncio.wait_for(shutdown_evt.wait(), timeout=5.0)
                await asyncio.sleep(0.2)
            finally:
                await rq_consumer.stop()
                sd_indexer.close()

            assert (
                await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_UPSERT, timeout_sec=5.0)
            ).message_id == str(mb_evt.event_id)
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT COUNT(*) FROM knowledge.source_documents WHERE source_key = 'POL-MICROBATCH'")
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
async def test_outbox_relay_two_phase_claim_stale_lease_mid_batch_and_skip_locked(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    relay_pool = create_ops_pool(ops_test_db_dsn, min_size=1, max_size=2)
    relay_engine_a = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    relay_engine_b = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    relay_sf_a, relay_sf_b = create_session_factory(relay_engine_a), create_session_factory(relay_engine_b)
    publisher = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
    await relay_pool.open(wait=True)
    await publisher.connect()

    try:
        payload_ok = json.dumps(
            {
                "title": "리스 테스트",
                "body": "본문",
                "metadata": {"dept_code": "INFRA", "department_name": "인프라팀", "category": "OPS"},
            },
            ensure_ascii=False,
        )
        stale_ok_id, stale_tok = await _insert_outbox_row(
            relay_pool,
            source_key="10",
            payload_json=payload_ok,
            content_hash=compute_content_hash("s1"),
            status="PUBLISHING",
            available_at_sql="NOW() - INTERVAL '60 seconds'",
        )
        fresh_id, _ = await _insert_outbox_row(
            relay_pool,
            source_key="11",
            payload_json=payload_ok,
            content_hash=compute_content_hash("f1"),
            status="PUBLISHING",
            available_at_sql="NOW() + INTERVAL '60 seconds'",
        )
        poison_id, _ = await _insert_outbox_row(
            relay_pool,
            source_key="12",
            payload_json=payload_ok,
            content_hash=compute_content_hash("p1"),
            status="PUBLISHING",
            retry_count=4,
            available_at_sql="NOW() - INTERVAL '30 seconds'",
        )
        assert stale_tok is not None

        relay = OutboxRelay(
            session_factory=relay_sf_a, publisher=publisher, lease_timeout_sec=60, batch_size=10, heartbeat_path=None
        )
        # Single CTE handles both stale reclaim (1) and expired DEAD_LETTER (1) -> processed == 2
        assert await relay.process_once() == 2
        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT status, retry_count, payload_json IS NULL, lock_token FROM ops.domain_outbox WHERE id = %s",
                (stale_ok_id,),
            )
            assert await cur.fetchone() == ("PUBLISHED", 1, True, None)
            await cur.execute("SELECT status FROM ops.domain_outbox WHERE id = %s", (fresh_id,))
            assert (await cur.fetchone())[0] == "PUBLISHING"
            await cur.execute(
                "SELECT status, retry_count, last_error FROM ops.domain_outbox WHERE id = %s", (poison_id,)
            )
            p_status, p_retries, p_err = await cur.fetchone()
            assert p_status == "DEAD_LETTER" and p_retries == 5 and p_err and "Lease expired" in p_err

        # Verify 2-branch get_ops_outbox_summary counts
        async with relay_sf_a() as session:
            summary = await get_ops_outbox_summary(session)
        assert summary == {"outbox_pending": 0, "outbox_publishing": 1, "outbox_dead_letter": 1}

        # Oversize > 200KiB -> DEAD_LETTER without blocking valid sibling
        oversize_payload = json.dumps(
            {
                "title": "초대용량",
                "body": "가" * 70_000,
                "metadata": {"dept_code": "GA", "department_name": "총무팀", "category": "NOTICE"},
            },
            ensure_ascii=False,
        )
        oversize_id, _ = await _insert_outbox_row(
            relay_pool,
            source_key="13",
            payload_json=oversize_payload,
            content_hash=compute_content_hash("ov"),
        )
        sibling_id, _ = await _insert_outbox_row(
            relay_pool, source_key="14", payload_json=payload_ok, content_hash=compute_content_hash("sib")
        )
        assert await relay.process_once() == 2
        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT status FROM ops.domain_outbox WHERE id = %s", (oversize_id,))
            assert (await cur.fetchone())[0] == "DEAD_LETTER"
            await cur.execute("SELECT status FROM ops.domain_outbox WHERE id = %s", (sibling_id,))
            assert (await cur.fetchone())[0] == "PUBLISHED"

        # Mid-batch broker outage (empty exception message -> type name fallback) releases unstarted rows to PENDING
        batch_ids = [
            (
                await _insert_outbox_row(
                    relay_pool,
                    source_key=str(20 + i),
                    payload_json=payload_ok,
                    content_hash=compute_content_hash(f"b{i}"),
                )
            )[0]
            for i in range(3)
        ]

        class _FailPub:
            async def connect(self) -> None:
                return None

            async def publish(self, _e: KnowledgeSyncEvent) -> None:
                raise ConnectionError()

            async def close(self) -> None:
                return None

        failing_relay = OutboxRelay(
            session_factory=relay_sf_a,
            publisher=_FailPub(),
            batch_size=10,
            backoff_min_sec=1.0,
            backoff_max_sec=15.0,
            heartbeat_path=None,
        )
        assert await failing_relay.process_once() == 1 and failing_relay.last_batch_had_broker_error is True
        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, status, retry_count, lock_token, last_error, available_at <= NOW()
                FROM ops.domain_outbox
                WHERE id = ANY(%s)
                ORDER BY id ASC
                """,
                (batch_ids,),
            )
            rows = await cur.fetchall()
        assert rows[0][:5] == (batch_ids[0], "PENDING", 1, None, "ConnectionError")
        assert rows[1] == (batch_ids[1], "PENDING", 0, None, None, True)
        assert rows[2] == (batch_ids[2], "PENDING", 0, None, None, True)

        # DB failure during _mark_dead_letter on malformed row still releases remaining claimed jobs to PENDING
        async with relay_pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("UPDATE ops.domain_outbox SET status = 'PUBLISHED' WHERE id = ANY(%s)", (batch_ids,))

        malformed_id, _ = await _insert_outbox_row(
            relay_pool,
            source_key="99",
            payload_json=None,
            content_hash=None,
            available_at_sql="NOW() - INTERVAL '2 seconds'",
        )
        innocent_sibling_id, _ = await _insert_outbox_row(
            relay_pool,
            source_key="100",
            payload_json=payload_ok,
            content_hash=compute_content_hash("innocent"),
            available_at_sql="NOW() - INTERVAL '1 second'",
        )

        class _BrokenDeadLetterRelay(OutboxRelay):
            async def _mark_dead_letter(self, job: Any, error_message: str) -> None:
                del job, error_message
                raise RuntimeError("simulated DB failure during dead-letter mark")

        broken_dl_relay = _BrokenDeadLetterRelay(
            session_factory=relay_sf_a, publisher=publisher, batch_size=10, heartbeat_path=None
        )
        with pytest.raises(RuntimeError, match="simulated DB failure"):
            await broken_dl_relay.process_once()

        async with relay_pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT status, lock_token, available_at <= NOW() FROM ops.domain_outbox WHERE id = %s",
                (innocent_sibling_id,),
            )
            assert await cur.fetchone() == ("PENDING", None, True)
        async with relay_pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                "UPDATE ops.domain_outbox SET status = 'PUBLISHED' WHERE id = ANY(%s)",
                ([malformed_id, innocent_sibling_id],),
            )

        # Dual concurrent OutboxRelay SKIP LOCKED claims 20 new rows with zero duplicates
        for idx in range(20):
            await _insert_outbox_row(
                relay_pool,
                source_key=str(500 + idx),
                payload_json=payload_ok,
                content_hash=compute_content_hash(f"r{idx}"),
            )

        published_keys: list[str] = []
        pub_lock = asyncio.Lock()

        class _RecPub:
            async def connect(self) -> None:
                return None

            async def publish(self, e: KnowledgeSyncEvent) -> None:
                await asyncio.sleep(0.005)
                async with pub_lock:
                    published_keys.append(e.source_key)

            async def close(self) -> None:
                return None

        rec_pub = _RecPub()
        c_a, c_b = await asyncio.gather(
            OutboxRelay(
                session_factory=relay_sf_a, publisher=rec_pub, batch_size=5, heartbeat_path=None
            ).drain_until_empty(),
            OutboxRelay(
                session_factory=relay_sf_b, publisher=rec_pub, batch_size=5, heartbeat_path=None
            ).drain_until_empty(),
        )
        assert c_a + c_b == 20 and len(published_keys) == 20 and len(set(published_keys)) == 20
    finally:
        await publisher.close()
        await relay_engine_a.dispose()
        await relay_engine_b.dispose()
        await relay_pool.close()


@pytest.mark.asyncio
async def test_rabbit_topology_delivery_limit_dlx_and_delete_retry_ttl(clean_rabbitmq_test_vhost: str) -> None:
    parsed = urlparse(clean_rabbitmq_test_vhost)
    host = parsed.hostname or "localhost"
    user = parsed.username or os.environ.get("RABBITMQ_DEFAULT_USER", "ops_flow")
    password = parsed.password or os.environ.get("RABBITMQ_DEFAULT_PASS", "ops_flow_pass")
    vhost_q = quote(parsed.path.lstrip("/") or "ops_flow_test", safe="")
    mgmt_port = int(os.environ.get("RABBITMQ_MGMT_HOST_PORT") or "15672")
    mgmt_base = f"http://{host}:{mgmt_port}/api"

    expected_queue_args: dict[str, dict[str, Any]] = {
        QUEUE_DLQ: {"x-queue-type": "quorum"},
        QUEUE_UPSERT: {
            "x-queue-type": "quorum",
            "x-delivery-limit": DELIVERY_LIMIT,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": QUEUE_DLQ,
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
        QUEUE_DELETE: {
            "x-queue-type": "quorum",
            "x-delivery-limit": DELIVERY_LIMIT,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": QUEUE_DLQ,
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
        QUEUE_UPSERT_RETRY: {
            "x-queue-type": "quorum",
            "x-message-ttl": UPSERT_RETRY_TTL_MS,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": QUEUE_UPSERT,
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
        QUEUE_DELETE_RETRY: {
            "x-queue-type": "quorum",
            "x-message-ttl": DELETE_RETRY_TTL_MS,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": QUEUE_DELETE,
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
    }

    async with httpx.AsyncClient(auth=(user, password), timeout=5.0) as client:
        assert (await client.get(f"{mgmt_base}/exchanges/{vhost_q}/{EXCHANGE_KNOWLEDGE_EVENTS}")).json()[
            "type"
        ] == "topic"
        for q_name, expected_args in expected_queue_args.items():
            q_data = (await client.get(f"{mgmt_base}/queues/{vhost_q}/{q_name}")).json()
            assert q_data["type"] == "quorum" and q_data["durable"] is True
            assert q_data["arguments"] == expected_args

    conn = await aio_pika.connect_robust(clean_rabbitmq_test_vhost, timeout=5.0)
    try:
        ch = await conn.channel(publisher_confirms=True, on_return_raises=True)
        topo = await declare_knowledge_topology(ch)
        crash_mid = str(uuid.uuid4())
        await topo["exchange"].publish(
            aio_pika.Message(
                body=b'{"probe":"dl"}',
                message_id=crash_mid,
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                headers={"x-trace-id": "a" * 32, "x-retry-count": 0, "x-source-queue": QUEUE_UPSERT},
            ),
            routing_key="ops.knowledge.upsert",
            mandatory=True,
        )
        for _ in range(8):
            msg = await topo[QUEUE_UPSERT].get(fail=False)
            if msg is None:
                await asyncio.sleep(0.1)
                msg = await topo[QUEUE_UPSERT].get(fail=False)
            if msg is None:
                break
            await msg.nack(requeue=True)
            await asyncio.sleep(0.05)

        dlq_msg = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DLQ, timeout_sec=5.0)
        assert dlq_msg.message_id == crash_mid and dlq_msg.headers.get("x-last-death-reason") == "delivery_limit"

        ttl_mid = str(uuid.uuid4())
        t0 = time.monotonic()
        await ch.default_exchange.publish(
            aio_pika.Message(
                body=b'{"probe":"ttl"}',
                message_id=ttl_mid,
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                headers={"x-trace-id": "b" * 32, "x-retry-count": 1, "x-source-queue": QUEUE_DELETE},
            ),
            routing_key=QUEUE_DELETE_RETRY,
            mandatory=True,
        )
        returned = await get_queue_one_message(clean_rabbitmq_test_vhost, QUEUE_DELETE, timeout_sec=15.0)
        assert 9.0 <= (time.monotonic() - t0) <= 15.0 and returned.message_id == ttl_mid
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_concurrent_race_trace_id_200kib_parity_and_chunk_hashes(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    await seed_standard_identities(ops_test_db_dsn)
    worker_pool = create_knowledge_pool(knowledge_test_db_dsn, min_size=2, max_size=6)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=4)
    worker_sf = create_session_factory(worker_engine)
    relay_engine = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    relay_sf = create_session_factory(relay_engine)
    await worker_pool.open(wait=True)

    try:
        # 1. Anchor row-lock serialization on concurrent UPSERT/DELETE (no advisory lock)
        indexer = KnowledgeIndexer(
            session_factory=worker_sf, embeddings=FakeEmbeddings(delay_sec=0.03), embed_max_concurrency=4
        )
        try:
            for r in range(1, 6):
                await asyncio.gather(
                    indexer.handle_event(
                        _board_event(f"race-{r}", body=f"body {r}"),
                        DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
                    ),
                    indexer.handle_event(
                        _board_event(f"race-{r}", op_type="DELETE"),
                        DeliveryContext(queue_name=QUEUE_DELETE, retry_count=0),
                    ),
                )
            async with worker_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM knowledge.rag_chunks AS c
                    JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
                    WHERE d.source_key LIKE 'race-%'
                    """
                )
                assert (await cur.fetchone())[0] == 0
                await cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM knowledge.source_documents
                    WHERE source_key LIKE 'race-%'
                      AND serving_status = 'DELETED'
                      AND serving_op_rank = 1
                      AND raw_body IS NULL
                      AND last_attempt_status = 'SYNCED'
                    """
                )
                assert (await cur.fetchone())[0] == 5
        finally:
            indexer.close()

        # 2. X-Trace-Id + near-exact 200 KiB parity + separate per-chunk vs document hashes
        propagated_trace = "deadbeef0123456789abcdef01234567"
        worker_traces: list[str | None] = []

        async def _rec_trace(_t: list[str]) -> None:
            worker_traces.append(trace_id_var.get())

        ret_app = create_retrieval_app(
            settings=make_retrieval_settings(knowledge_test_db_dsn, allow_eval_search_mode=True),
            embeddings=FakeEmbeddings(),
            reranker=FakeReranker(),
            open_db_pool=True,
        )
        rmq_pub, rmq_consumer = (
            RabbitMQEventPublisher(clean_rabbitmq_test_vhost),
            RabbitMQEventConsumer(clean_rabbitmq_test_vhost),
        )
        trace_indexer = KnowledgeIndexer(
            session_factory=worker_sf, embeddings=FakeEmbeddings(on_embed_documents=_rec_trace)
        )
        await rmq_pub.connect()
        try:
            await rmq_consumer.start(QUEUE_UPSERT, trace_indexer.handle_event, prefetch_count=1)
            async with ret_app.router.lifespan_context(ret_app):
                ret_http = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=ret_app), base_url="http://retrieval-test"
                )
                ops_app = create_app(
                    settings=make_ops_settings(ops_test_db_dsn),
                    retrieval_client=RetrievalClient(
                        base_url="http://retrieval-test", internal_api_token=INTERNAL_TOKEN, http_client=ret_http
                    ),
                    open_db_pool=True,
                    open_redis=False,
                )
                try:
                    async with ops_app.router.lifespan_context(ops_app):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=ops_app), base_url="http://ops-test"
                        ) as client:
                            overhead = len(
                                serialize_event_checked(
                                    _policy_event(
                                        "POL-EXACT200K", title="경계 규정", body="", trace_id=propagated_trace
                                    )
                                )
                            )
                            body_bytes = MAX_EVENT_PAYLOAD_BYTES - overhead - 2
                            near_cap = ("가" * (body_bytes // 3)) + ("a" * (body_bytes % 3))
                            cr = await client.post(
                                "/api/v1/policies",
                                json={
                                    "doc_code": "POL-EXACT200K",
                                    "title": "경계 규정",
                                    "content_md": near_cap,
                                    "effective_date": "2026-12-16",
                                },
                                headers={**OPERATOR_HEADERS, "X-Trace-Id": propagated_trace},
                            )
                            assert cr.status_code == 201 and cr.headers["x-trace-id"] == propagated_trace
                            assert (
                                await OutboxRelay(
                                    session_factory=relay_sf, publisher=rmq_pub, batch_size=10, heartbeat_path=None
                                ).drain_until_empty()
                                == 1
                            )

                            async def _synced_200k() -> bool:
                                async with worker_pool.connection() as conn, conn.cursor() as cur:
                                    await cur.execute(
                                        "SELECT last_attempt_status FROM knowledge.source_documents WHERE source_key = 'POL-EXACT200K'"
                                    )
                                    return await cur.fetchone() == ("SYNCED",)

                            await wait_until(_synced_200k, timeout_sec=5.0, description="200KiB policy synced")
                            async with worker_pool.connection() as conn, conn.cursor() as cur:
                                await cur.execute(
                                    """
                                    SELECT c.content, c.content_hash
                                    FROM knowledge.rag_chunks AS c
                                    JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
                                    WHERE d.source_key = 'POL-EXACT200K'
                                    """
                                )
                                chunk_rows = await cur.fetchall()
                            assert len(chunk_rows) > 32 and all(h == compute_content_hash(c) for c, h in chunk_rows)
                            assert propagated_trace in worker_traces
                            assert (
                                await client.get("/api/v1/rag/sync-status", headers={"X-Trace-Id": propagated_trace})
                            ).headers["x-trace-id"] == propagated_trace
                finally:
                    await ret_http.aclose()
        finally:
            await rmq_consumer.stop()
            trace_indexer.close()
            await rmq_pub.close()
    finally:
        await worker_engine.dispose()
        await relay_engine.dispose()
        await worker_pool.close()


@pytest.mark.asyncio
async def test_relay_daemon_startup_retry_signal_race_and_bounded_drain(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    tmp_path: Path,
) -> None:
    del migrated_test_db
    validate_worker_settings(
        KnowledgeWorkerSettings(_env_file=None, app_env="production", litellm_master_key="dev-litellm-master-key")
    )
    with pytest.raises(RuntimeError, match="RABBITMQ_URL"):
        validate_worker_settings(
            KnowledgeWorkerSettings(_env_file=None, app_env="production", rabbitmq_url="http://bad-broker")
        )

    hb_file = tmp_path / "relay.heartbeat"
    attempts = 0
    connected_evt = asyncio.Event()

    class _FlakyPub:
        async def connect(self) -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                assert not hb_file.exists()
                raise ConnectionError("broker starting")
            connected_evt.set()

        async def publish(self, _e: KnowledgeSyncEvent) -> None:
            return None

        async def close(self) -> None:
            return None

    stop_evt = asyncio.Event()
    task = asyncio.create_task(
        run_relay(
            RelaySettings(
                ops_db_dsn=ops_test_db_dsn,
                poll_interval_sec=0.05,
                backoff_min_sec=0.05,
                backoff_max_sec=0.2,
                heartbeat_path=str(hb_file),
            ),
            publisher=_FlakyPub(),
            shutdown_event=stop_evt,
            drain_timeout_sec=1.0,
        )
    )
    await asyncio.wait_for(connected_evt.wait(), timeout=3.0)
    await wait_until(lambda: asyncio.sleep(0, result=hb_file.exists()), timeout_sec=2.0, description="relay heartbeat")
    stop_evt.set()
    await asyncio.wait_for(task, timeout=3.0)

    # Pre-set shutdown skips connect and avoids writing heartbeat
    hb_pre = tmp_path / "pre.hb"
    pre_evt = asyncio.Event()
    pre_evt.set()
    await asyncio.wait_for(
        run_relay(
            RelaySettings(ops_db_dsn=ops_test_db_dsn, heartbeat_path=str(hb_pre)),
            publisher=_FlakyPub(),
            shutdown_event=pre_evt,
            drain_timeout_sec=1.0,
        ),
        timeout=3.0,
    )
    assert not hb_pre.exists()

    # Bounded drain cancels hung publish()
    async with create_ops_pool(ops_test_db_dsn, min_size=1, max_size=2) as pool:
        await _insert_outbox_row(pool, source_key="999", op_type="DELETE", trace_id="9" * 32)
    pub_started = asyncio.Event()

    class _HangPub:
        async def connect(self) -> None:
            return None

        async def publish(self, _e: KnowledgeSyncEvent) -> None:
            pub_started.set()
            await asyncio.sleep(60.0)

        async def close(self) -> None:
            return None

    d_stop = asyncio.Event()
    d_task = asyncio.create_task(
        run_relay(
            RelaySettings(ops_db_dsn=ops_test_db_dsn, poll_interval_sec=0.05, heartbeat_path=str(tmp_path / "d.hb")),
            publisher=_HangPub(),
            shutdown_event=d_stop,
            drain_timeout_sec=0.3,
        )
    )
    await asyncio.wait_for(pub_started.wait(), timeout=3.0)
    t0 = time.monotonic()
    d_stop.set()
    await asyncio.wait_for(d_task, timeout=2.0)
    assert (time.monotonic() - t0) < 1.5
