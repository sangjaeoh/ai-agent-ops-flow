from __future__ import annotations

from uuid import UUID

import pytest
from pgvector import HalfVector
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import psycopg as pg_psycopg

from app.knowledge.api.search.repository import (
    build_dense_candidates_stmt,
    build_fts_candidates_stmt,
    configure_search_read_transaction,
    fetch_dense_candidates,
)
from app.knowledge.api.search.service import PostgresHybridRetriever
from app.knowledge.common.tokenizer import build_tsquery
from app.knowledge.worker.service import KnowledgeIndexer
from app.ops.worker.service import OutboxRelay
from app.shared.broker.protocol import QUEUE_UPSERT, DeliveryContext
from app.shared.broker.rabbitmq import RabbitMQEventConsumer, RabbitMQEventPublisher
from app.shared.contracts.content import compute_content_hash
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.contracts.ids import new_uuidv7
from app.shared.db.sqlalchemy import create_async_pg_engine, create_session_factory
from scripts.eval_benchmark import compute_hit_at_k, compute_mrr
from scripts.seed_data import seed_database
from tests.helpers import FakeEmbeddings, FakeReranker
from tests.integration.helpers import SCENARIO2_QUERY, wait_until


@pytest.mark.asyncio
async def test_halfvec_hybrid_vector_lexical_search_content_hash_and_zero_vector_guard(
    migrated_test_db: str,
    knowledge_test_db_dsn: str,
) -> None:
    """Standalone halfvec(1024) test verifying source_documents parent join, content_hash,
    post:<uuid> doc_key, 2-channel hybrid/vector/lexical modes, and NaN zero-vector discard.
    """
    del migrated_test_db
    retrieval_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=4, max_overflow=0)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=2)
    retrieval_sf = create_session_factory(retrieval_engine)
    embeddings = FakeEmbeddings()
    reranker = FakeReranker()
    indexer = KnowledgeIndexer(session_factory=create_session_factory(worker_engine), embeddings=embeddings)

    try:
        post_uuid = str(new_uuidv7())
        post_body = "12월 연말 회식비는 총무팀 예외 승인으로 1인당 80,000원까지 지원됩니다."
        pol_body = "# 사내 경비 규정 (POL-EXPENSE)\n## 제4조 2항\n일반 식비 및 회식비 한도는 1인당 50,000원입니다."
        await indexer.handle_event(
            KnowledgeSyncEvent(
                source_type="BOARD_POST",
                source_key=post_uuid,
                source_version=1,
                op_type="UPSERT",
                op_rank=0,
                content_hash=compute_content_hash(post_body),
                trace_id="a" * 32,
                payload=EventPayload(
                    title="12월 연말 회식비 예외 안내",
                    body=post_body,
                    metadata=EventMetadata(dept_code="GA", department_name="총무팀", category="NOTICE"),
                ),
            ),
            DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
        )
        await indexer.handle_event(
            KnowledgeSyncEvent(
                source_type="POLICY_DOC",
                source_key="POL-EXPENSE",
                source_version=1,
                op_type="UPSERT",
                op_rank=0,
                content_hash=compute_content_hash(pol_body),
                trace_id="b" * 32,
                payload=EventPayload(
                    title="사내 경비 규정",
                    body=pol_body,
                    metadata=EventMetadata(doc_code="POL-EXPENSE", effective_date="2026-01-01"),
                ),
            ),
            DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=0),
        )

        # Insert zero-vector parent + chunk -> vector & hybrid channels must discard NaN cosine similarity
        zero_doc_id = new_uuidv7()
        zero_chunk_id = new_uuidv7()
        async with retrieval_sf() as session, session.begin():
            await session.execute(
                text(
                    """
                    INSERT INTO knowledge.source_documents (
                        id, source_type, source_key, title, serving_status, serving_version,
                        serving_op_rank, last_attempt_version, last_attempt_op_rank, last_attempt_status
                    )
                    VALUES (:doc_id, 'BOARD_POST', 'zero-vec-post', '영벡터 문서', 'ACTIVE', 1, 0, 1, 0, 'SYNCED')
                    """
                ),
                {"doc_id": zero_doc_id},
            )
            await session.execute(
                text(
                    """
                    INSERT INTO knowledge.rag_chunks (
                        id, source_document_id, chunk_index, section_title,
                        content, tokenized_content, embedding, content_hash
                    )
                    VALUES (
                        :chunk_id, :doc_id, 0, 'zero', '영벡터 테스트 청크', '영벡터 테스트',
                        CAST(:vec AS extensions.halfvec), 'zero-vec-hash'
                    )
                    """
                ),
                {
                    "chunk_id": zero_chunk_id,
                    "doc_id": zero_doc_id,
                    "vec": HalfVector([0.0] * 1024).to_text(),
                },
            )

        retriever = PostgresHybridRetriever(
            session_factory=retrieval_sf,
            embeddings=embeddings,
            reranker=reranker,
            rerank_top_k=12,
            rerank_score_threshold=0.35,
        )

        h_res = await retriever.search(SCENARIO2_QUERY, top_k=5, mode="hybrid_rerank")
        assert not h_res.abstained
        doc_keys = [item.doc_key for item in h_res.items]
        assert f"post:{post_uuid}" in doc_keys
        assert "policy:POL-EXPENSE" in doc_keys
        assert all(item.source_key != "zero-vec-post" for item in h_res.items)
        for item in h_res.items:
            assert isinstance(item.chunk_id, UUID)
            assert item.chunk_id.version == 7
            assert item.content_hash == compute_content_hash(item.content)
            assert set(item.channel_ranks).issubset({"dense", "fts"})

        # Direct dense channel & read-transaction isolation check: zero-vector NaN MUST be excluded
        async with retrieval_sf() as session, session.begin():
            await configure_search_read_transaction(
                session,
                statement_timeout_ms=3000,
                enable_hnsw_iterative_scan=True,
            )
            assert (await session.execute(text("SHOW transaction_isolation"))).scalar_one() == "repeatable read"
            assert (await session.execute(text("SHOW transaction_read_only"))).scalar_one() == "on"
            assert (await session.execute(text("SHOW hnsw.iterative_scan"))).scalar_one() == "relaxed_order"

            dense_candidates = await fetch_dense_candidates(
                session,
                query_vec=HalfVector(await embeddings.aembed_query("경비 규정 50,000원")),
                limit=20,
            )
        assert dense_candidates
        assert all(cand.chunk_id != zero_chunk_id for cand in dense_candidates)

        v_res = await retriever.search("경비 규정 50,000원", top_k=5, mode="vector")
        assert not v_res.abstained
        assert all(item.source_key != "zero-vec-post" for item in v_res.items)
        assert v_res.items[0].channel_ranks["dense"] == 1
        assert all(item.score >= 0.35 for item in v_res.items)

        l_res = await retriever.search("POL-EXPENSE 제4조", top_k=5, mode="lexical")
        assert not l_res.abstained
        assert any(item.doc_key == "policy:POL-EXPENSE" for item in l_res.items)
        assert all(set(item.channel_ranks) == {"fts"} for item in l_res.items)
    finally:
        indexer.close()
        await retrieval_engine.dispose()
        await worker_engine.dispose()


@pytest.mark.asyncio
async def test_seed_explain_analyze_two_indexes_and_hybrid_search_scenario2(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    # 1. Idempotent seed_database() populates ops.* and ops.domain_outbox (25 docs)
    first_seed = await seed_database(ops_test_db_dsn)
    assert first_seed["departments_inserted"] == 10
    assert first_seed["users_inserted"] == 11
    assert first_seed["policies_inserted"] == 10
    assert first_seed["posts_inserted"] == 15
    assert first_seed["outbox_inserted"] == 25
    assert first_seed["expected_doc_count"] == 25

    second_seed = await seed_database(ops_test_db_dsn)
    assert second_seed["departments_inserted"] == 0
    assert second_seed["users_inserted"] == 0
    assert second_seed["policies_inserted"] == 0
    assert second_seed["posts_inserted"] == 0
    assert second_seed["outbox_inserted"] == 0

    from scripts.eval.config import load_post_alias_maps

    alias_to_uuid, _uuid_to_alias, _uuid_to_title = load_post_alias_maps()

    def _doc_key_for_alias(alias: str) -> str:
        return f"post:{alias_to_uuid[alias]}"

    # 2. Relay & index all 25 docs via RabbitMQ into knowledge.*
    relay_engine = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    worker_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=2)
    retrieval_engine = create_async_pg_engine(knowledge_test_db_dsn, pool_size=4, max_overflow=0)
    retrieval_sf = create_session_factory(retrieval_engine)
    publisher = RabbitMQEventPublisher(clean_rabbitmq_test_vhost)
    upsert_consumer = RabbitMQEventConsumer(clean_rabbitmq_test_vhost)
    embeddings = FakeEmbeddings()
    reranker = FakeReranker()
    indexer = KnowledgeIndexer(session_factory=create_session_factory(worker_engine), embeddings=embeddings)

    await publisher.connect()
    try:
        await upsert_consumer.start(QUEUE_UPSERT, indexer.handle_event, prefetch_count=1)
        relay = OutboxRelay(
            session_factory=create_session_factory(relay_engine),
            publisher=publisher,
            batch_size=20,
            heartbeat_path=None,
        )
        relayed = await relay.drain_until_empty()
        assert relayed == 25

        async def _all_25_synced() -> bool:
            async with retrieval_sf() as session:
                cnt = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM knowledge.source_documents "
                            "WHERE serving_status = 'ACTIVE' AND last_attempt_status = 'SYNCED'"
                        )
                    )
                ).scalar_one()
                return int(cnt) == 25

        await wait_until(_all_25_synced, timeout_sec=10.0, description="25 seeded docs synced")

        # 3. ANALYZE knowledge.rag_chunks + EXPLAIN ANALYZE both separated channel indexes
        async with retrieval_engine.connect() as conn:
            autocommit_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit_conn.execute(text("ANALYZE knowledge.rag_chunks"))

        query_vec = HalfVector(await embeddings.aembed_query(SCENARIO2_QUERY))
        tsquery_str = build_tsquery(SCENARIO2_QUERY)
        dialect = pg_psycopg.dialect()
        dense_compiled = str(build_dense_candidates_stmt().compile(dialect=dialect))
        fts_compiled = str(build_fts_candidates_stmt().compile(dialect=dialect))

        async with retrieval_sf() as session, session.begin():
            await configure_search_read_transaction(
                session,
                statement_timeout_ms=3000,
                enable_hnsw_iterative_scan=True,
            )
            await session.execute(text("SET LOCAL enable_seqscan = OFF"))
            sa_conn = await session.connection()
            dense_plan_rows = (
                await sa_conn.exec_driver_sql(
                    f"EXPLAIN ANALYZE {dense_compiled}",
                    {"param_1": 1.0, "query_vec": query_vec.to_text(), "limit": 20},
                )
            ).all()
            fts_plan_rows = (
                await sa_conn.exec_driver_sql(
                    f"EXPLAIN ANALYZE {fts_compiled}",
                    {"to_tsquery_1": "simple", "tsquery": tsquery_str, "limit": 20},
                )
            ).all()

        dense_plan_text = "\n".join(str(row[0]) for row in dense_plan_rows)
        fts_plan_text = "\n".join(str(row[0]) for row in fts_plan_rows)

        assert "Index Scan using idx_rag_chunks_embedding_hnsw" in dense_plan_text
        assert "Bitmap Index Scan on idx_rag_chunks_tsv_gin" in fts_plan_text

        # 4. Hybrid RRF + Rerank search quality, Scenario 2, Abstention, Edge queries
        retriever = PostgresHybridRetriever(
            session_factory=retrieval_sf,
            embeddings=embeddings,
            reranker=reranker,
            rerank_top_k=12,
            rerank_score_threshold=0.35,
        )

        for mixed_query in ("POL-EXPENSE 제4조 2항", "pol-expense 제4조 2항", "Pol-Expense 경비 한도"):
            res = await retriever.search(mixed_query, top_k=5, mode="hybrid_rerank")
            assert not res.abstained
            assert any(item.doc_key == "policy:POL-EXPENSE" for item in res.items)

        sc2_hybrid = await retriever.search(SCENARIO2_QUERY, top_k=5, mode="hybrid_rerank")
        assert not sc2_hybrid.abstained
        top5_keys = [item.doc_key for item in sc2_hybrid.items]
        assert "policy:POL-EXPENSE" in top5_keys
        assert _doc_key_for_alias("seed_dec_dinner") in top5_keys
        assert any("제4조" in item.content and "50,000원" in item.content for item in sc2_hybrid.items)
        assert any("80,000원" in item.content and "총무팀" in item.content for item in sc2_hybrid.items)

        comparison_queries: list[tuple[str, list[str]]] = [
            (SCENARIO2_QUERY, ["policy:POL-EXPENSE", _doc_key_for_alias("seed_dec_dinner")]),
            ("POL-EXPENSE 제4조 2항", ["policy:POL-EXPENSE"]),
            ("pol-expense 제5조", ["policy:POL-EXPENSE", _doc_key_for_alias("seed_edu_budget_q4")]),
            ("POL-LEAVE 제5조 연차 이월", ["policy:POL-LEAVE", _doc_key_for_alias("seed_year_end_leave")]),
            ("POL-SECURITY 제3조 Webhook", ["policy:POL-SECURITY", _doc_key_for_alias("seed_webhook_channel_guide")]),
            ("회의실 노쇼", [_doc_key_for_alias("seed_meeting_room_booking")]),
            ("VPN 점검", [_doc_key_for_alias("seed_vpn_maintenance")]),
            ("사원증 분실", [_doc_key_for_alias("seed_office_access_card")]),
        ]
        hybrid_hits: list[float] = []
        hybrid_mrrs: list[float] = []
        vector_hits: list[float] = []
        vector_mrrs: list[float] = []
        for query_text, expected_keys in comparison_queries:
            h_res = await retriever.search(query_text, top_k=5, mode="hybrid_rerank")
            v_res = await retriever.search(query_text, top_k=5, mode="vector")
            h_hit = compute_hit_at_k([i.doc_key for i in h_res.items], expected_keys, k=5)
            h_mrr = compute_mrr([i.doc_key for i in h_res.items], expected_keys)
            v_hit = compute_hit_at_k([i.doc_key for i in v_res.items], expected_keys, k=5)
            v_mrr = compute_mrr([i.doc_key for i in v_res.items], expected_keys)
            assert h_hit >= v_hit
            assert h_mrr >= v_mrr
            hybrid_hits.append(h_hit)
            hybrid_mrrs.append(h_mrr)
            vector_hits.append(v_hit)
            vector_mrrs.append(v_mrr)

        assert (sum(hybrid_hits) / len(hybrid_hits)) == 1.0
        assert (sum(hybrid_mrrs) / len(hybrid_mrrs)) == pytest.approx(1.0)
        assert (sum(hybrid_hits) / len(hybrid_hits)) > (sum(vector_hits) / len(vector_hits))
        assert (sum(hybrid_mrrs) / len(hybrid_mrrs)) > (sum(vector_mrrs) / len(vector_mrrs))

        sc2_lexical = await retriever.search(SCENARIO2_QUERY, top_k=5, mode="lexical")
        assert not sc2_lexical.abstained
        assert any(item.doc_key == "policy:POL-EXPENSE" for item in sc2_lexical.items)

        neg_res = await retriever.search("화성 식민지 우주선 발사 일정 알려줘", top_k=5, mode="hybrid_rerank")
        assert neg_res.abstained is True
        assert neg_res.items == []
        assert neg_res.signal == "NO_RELEVANT_DOCUMENTS"

        for edge_query in ("", "   ", "!@#$%^&*():|<>'\"", "a"):
            for mode in ("hybrid_rerank", "lexical", "vector"):
                edge_res = await retriever.search(edge_query, top_k=5, mode=mode)  # type: ignore[arg-type]
                if not edge_query.strip() or (mode == "lexical" and edge_query == "!@#$%^&*():|<>'\""):
                    assert edge_res.abstained is True
                    assert edge_res.signal == "NO_RELEVANT_DOCUMENTS"
    finally:
        await upsert_consumer.stop()
        indexer.close()
        await publisher.close()
        await retrieval_engine.dispose()
        await worker_engine.dispose()
        await relay_engine.dispose()
