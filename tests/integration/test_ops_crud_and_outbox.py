from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from psycopg import errors
from sqlalchemy import text as sa_text

from app.knowledge.api.main import create_retrieval_app
from app.knowledge.common.config import RetrievalSettings
from app.knowledge.common.ml_client import MLServiceUnavailableError
from app.ops.api.infra.retrieval_client import RetrievalClient
from app.ops.api.main import create_app
from app.ops.worker.repository import claim_outbox_batch, release_claimed_rows
from app.ops.worker.service import OutboxRelay
from app.shared.broker.protocol import QUEUE_DELETE, QUEUE_UPSERT
from app.shared.broker.rabbitmq import RabbitMQEventConsumer, RabbitMQEventPublisher
from app.shared.contracts.ids import new_uuidv7
from app.shared.db.pool import create_knowledge_pool, create_ops_pool
from app.shared.db.sqlalchemy import create_async_pg_engine, create_session_factory
from scripts.seed_data import wait_for_sync_completion
from tests.helpers import FakeEmbeddings, FakeReranker
from tests.integration.helpers import (
    INTERNAL_AUTH_HEADERS,
    INTERNAL_TOKEN,
    MEMBER_HEADERS,
    OPERATOR_HEADERS,
    OPS_CONSOLE_HEADERS,
    make_ops_settings,
    make_retrieval_settings,
    seed_department,
    seed_standard_identities,
    wait_until,
)


@pytest.mark.asyncio
async def test_directory_rbac_departments_policies_concurrency_and_outbox_cte(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 2 ops 경계: 디렉터리(local/prod), OPERATOR/MEMBER 403, 422 invalid_department,
    uq_departments_active_name, 규정 동시 최초 생성 409 및 비활성화→재활성화, 단일 CTE 아웃박스 선점·반납을 검증한다.
    """
    del migrated_test_db
    await seed_standard_identities(ops_test_db_dsn)

    # 1. Partial unique index uq_departments_active_name: duplicate active fails, reusing inactive name succeeds
    async with await psycopg.AsyncConnection.connect(ops_test_db_dsn, autocommit=False, prepare_threshold=None) as conn:
        with pytest.raises(errors.UniqueViolation):
            async with conn.transaction(), conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO ops.departments (id, dept_code, name, is_active) VALUES (%s, 'GA2', '총무팀', TRUE)",
                    (new_uuidv7(),),
                )
        # Reusing inactive department name ('구사업부') for a new active department must succeed
        reused_id = await seed_department(ops_test_db_dsn, dept_code="NEW_BIZ", name="구사업부", is_active=True)
        assert isinstance(reused_id, UUID)

    # 2. Local mode API tests
    ops_app = create_app(
        settings=make_ops_settings(ops_test_db_dsn),
        open_db_pool=True,
        open_redis=False,
    )
    async with ops_app.router.lifespan_context(ops_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ops_app),
            base_url="http://ops-test",
        ) as client:
            # GET /api/v1/departments: active only, sorted by dept_code, auth required
            assert (await client.get("/api/v1/departments", headers={"X-User-Id": "UNKNOWN"})).status_code == 401
            inactive_resp = await client.get("/api/v1/departments", headers={"X-User-Id": "EMP-INACTIVE"})
            assert inactive_resp.status_code == 403
            assert inactive_resp.json()["code"] == "user_inactive"

            depts_resp = await client.get("/api/v1/departments", headers=MEMBER_HEADERS)
            assert depts_resp.status_code == 200
            dept_codes = [d["dept_code"] for d in depts_resp.json()]
            assert dept_codes == ["BACKEND", "GA", "NEW_BIZ"]
            assert "LEGACY" not in dept_codes

            # GET /api/v1/users (local): switching_enabled=True, non-employee & terminated unified
            users_resp = await client.get("/api/v1/users", headers=MEMBER_HEADERS)
            assert users_resp.status_code == 200
            users_body = users_resp.json()
            assert users_body["switching_enabled"] is True
            assert users_body["current_user"]["user_key"] == "EMP-001"
            assert users_body["current_user"]["actor_role"] == "MEMBER"
            assert users_body["current_user"]["has_employee_profile"] is True
            assert users_body["current_user"]["dept_code"] == "BACKEND"

            by_key = {item["user_key"]: item for item in users_body["items"]}
            assert "EMP-INACTIVE" not in by_key
            assert by_key["ops-console"]["has_employee_profile"] is False
            assert by_key["ops-console"]["dept_code"] is None
            assert by_key["ops-console"]["department_name"] is None
            assert by_key["ops-console"]["actor_role"] == "OPERATOR"
            assert by_key["EMP-TERM"]["has_employee_profile"] is False
            assert by_key["EMP-TERM"]["dept_code"] is None
            assert by_key["EMP-TERM"]["department_name"] is None

            # RBAC: MEMBER denied writes with 403 operator_required
            member_post = await client.post(
                "/api/v1/posts",
                json={"title": "권한없음", "content": "거부", "category": "NOTICE", "dept_code": "GA"},
                headers=MEMBER_HEADERS,
            )
            assert member_post.status_code == 403
            assert member_post.json()["code"] == "operator_required"

            member_pol = await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-DENY", "title": "권한없음", "content_md": "# 거부"},
                headers=MEMBER_HEADERS,
            )
            assert member_pol.status_code == 403
            assert member_pol.json()["code"] == "operator_required"

            # 422 invalid_department for unknown or inactive dept_code
            for bad_dept in ("NO_SUCH_DEPT", "LEGACY"):
                bad_resp = await client.post(
                    "/api/v1/posts",
                    json={"title": "부서오류", "content": "본문", "category": "NOTICE", "dept_code": bad_dept},
                    headers=OPERATOR_HEADERS,
                )
                assert bad_resp.status_code == 422
                assert bad_resp.json()["code"] == "invalid_department"

            # Create post as OPERATOR (dept_code normalized to upper), then update with invalid dept -> 422
            created = await client.post(
                "/api/v1/posts",
                json={"title": "정상 공지", "content": "본문", "category": "NOTICE", "dept_code": " ga "},
                headers=OPERATOR_HEADERS,
            )
            assert created.status_code == 201
            post_body = created.json()
            assert UUID(post_body["id"]).version == 7
            assert post_body["dept_code"] == "GA"
            assert post_body["department_name"] == "총무팀"
            assert post_body["deleted_at"] is None
            assert "seed_key" not in post_body and "is_deleted" not in post_body

            put_bad_dept = await client.put(
                f"/api/v1/posts/{post_body['id']}",
                json={
                    "title": "수정",
                    "content": "본문2",
                    "category": "OPS",
                    "dept_code": "LEGACY",
                    "version": 1,
                },
                headers=OPERATOR_HEADERS,
            )
            assert put_bad_dept.status_code == 422
            assert put_bad_dept.json()["code"] == "invalid_department"

            # Policies: deterministic concurrent first-create race -> one 201 and one 409 version_conflict
            from app.ops.api.policies import service as policies_service

            orig_lock_policy = policies_service.lock_policy_by_code
            race_arrived = 0
            race_release = asyncio.Event()

            async def _synchronized_lock_policy(session: Any, doc_code: str) -> Any:
                nonlocal race_arrived
                locked = await orig_lock_policy(session, doc_code)
                if doc_code == "POL-RACE" and locked is None:
                    race_arrived += 1
                    if race_arrived >= 2:
                        race_release.set()
                    await asyncio.wait_for(race_release.wait(), timeout=5.0)
                return locked

            monkeypatch.setattr(policies_service, "lock_policy_by_code", _synchronized_lock_policy)
            try:
                c1, c2 = await asyncio.gather(
                    client.post(
                        "/api/v1/policies",
                        json={"doc_code": "POL-RACE", "title": "경합 A", "content_md": "# A"},
                        headers=OPERATOR_HEADERS,
                    ),
                    client.post(
                        "/api/v1/policies",
                        json={"doc_code": "POL-RACE", "title": "경합 B", "content_md": "# B"},
                        headers=OPS_CONSOLE_HEADERS,
                    ),
                )
            finally:
                monkeypatch.setattr(policies_service, "lock_policy_by_code", orig_lock_policy)

            statuses = sorted([c1.status_code, c2.status_code])
            assert statuses == [201, 409], f"Expected [201, 409], got {statuses}: {c1.text} | {c2.text}"
            winner = c1 if c1.status_code == 201 else c2
            loser = c2 if c1.status_code == 201 else c1
            assert loser.json()["code"] == "version_conflict"
            winner_body = winner.json()
            assert UUID(winner_body["id"]).version == 7
            assert UUID(winner_body["revision_id"]).version == 7
            assert winner_body["version"] == 1
            assert winner_body["is_active"] is True

            # Revise -> v2, deactivate -> current_version=NULL, reactivate -> v3
            v2 = await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-RACE", "title": "개정 v2", "content_md": "# v2"},
                headers=OPERATOR_HEADERS,
            )
            assert v2.status_code == 201
            assert v2.json()["version"] == 2
            assert v2.json()["id"] == winner_body["id"]
            assert v2.json()["revision_id"] != winner_body["revision_id"]

            deact = await client.delete("/api/v1/policies/POL-RACE", headers=OPERATOR_HEADERS)
            assert deact.status_code == 204
            assert (await client.delete("/api/v1/policies/POL-RACE", headers=OPERATOR_HEADERS)).status_code == 404

            v3 = await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-RACE", "title": "재활성화 v3", "content_md": "# v3"},
                headers=OPERATOR_HEADERS,
            )
            assert v3.status_code == 201
            assert v3.json()["version"] == 3
            assert v3.json()["id"] == winner_body["id"]

    # 3. Production mode directory & fail-closed X-User-Id boundary
    prod_settings = make_ops_settings(
        ops_test_db_dsn,
        app_env="production",
        default_user_id="",
    ).model_copy(
        update={
            "internal_api_token": "prod-internal-secret-value",
            "litellm_master_key": "prod-litellm-secret-value",
            "ops_db_dsn": ops_test_db_dsn,
            "redis_lock_url": "redis://:ProdRedisPass99@redis.prod.internal:6379/0",
        }
    )
    # Bypass host/password check for localhost test DSN via direct unit/prod test; test directory behavior with prod settings
    prod_app = create_app(
        settings=make_ops_settings(ops_test_db_dsn, app_env="local", default_user_id=""),
        open_db_pool=True,
        open_redis=False,
    )
    async with prod_app.router.lifespan_context(prod_app):
        # Flip runtime settings to production after startup to test runtime production behavior against local PG
        prod_app.state.runtime.settings = prod_settings
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=prod_app),
            base_url="http://ops-prod-test",
        ) as prod_client:
            assert (await prod_client.get("/api/v1/users")).status_code == 401
            assert (await prod_client.get("/api/v1/departments")).status_code == 401

            prod_users = await prod_client.get("/api/v1/users", headers=MEMBER_HEADERS)
            assert prod_users.status_code == 200
            prod_body = prod_users.json()
            assert prod_body["switching_enabled"] is False
            assert prod_body["items"] == []
            assert prod_body["current_user"]["user_key"] == "EMP-001"
            assert prod_body["current_user"]["actor_role"] == "MEMBER"

    # 4. Single-CTE claim_outbox_batch (PENDING + expired reclaim + expired DEAD_LETTER) & release_claimed_rows
    engine = create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)
    sf = create_session_factory(engine)
    try:
        pending_id = new_uuidv7()
        reclaim_id = new_uuidv7()
        exhausted_id = new_uuidv7()
        async with (
            await psycopg.AsyncConnection.connect(ops_test_db_dsn, autocommit=False, prepare_threshold=None) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute("DELETE FROM ops.domain_outbox")
            await cur.execute(
                """
                INSERT INTO ops.domain_outbox (
                    id, source_type, source_key, source_version, op_type, trace_id,
                    status, retry_count, max_retries, lock_token, available_at, last_error
                )
                VALUES
                    (%s, 'POLICY_DOC', 'POL-P', 1, 'DELETE', 't1', 'PENDING', 0, 5, NULL, NOW() - INTERVAL '30 seconds', NULL),
                    (%s, 'POLICY_DOC', 'POL-R', 1, 'DELETE', 't2', 'PUBLISHING', 1, 5, gen_random_uuid(), NOW() - INTERVAL '20 seconds', NULL),
                    (%s, 'POLICY_DOC', 'POL-D', 1, 'DELETE', 't3', 'PUBLISHING', 4, 5, gen_random_uuid(), NOW() - INTERVAL '10 seconds', '   ')
                """,
                (pending_id, reclaim_id, exhausted_id),
            )

        async with sf() as session, session.begin():
            claimed, dead_lettered = await claim_outbox_batch(session, batch_size=10, lease_timeout_sec=60)

        assert [r.id for r in claimed] == [pending_id, reclaim_id]
        assert claimed[0].retry_count == 0
        assert claimed[1].retry_count == 2
        assert claimed[0].lock_token != claimed[1].lock_token
        assert len(dead_lettered) == 1
        assert dead_lettered[0].id == exhausted_id
        assert dead_lettered[0].last_error == "Lease expired after maximum retries"

        # Release claimed rows -> back to PENDING with available_at <= NOW() immediately re-claimable
        async with sf() as session, session.begin():
            await release_claimed_rows(session, [(r.id, r.lock_token) for r in claimed])

        async with sf() as session, session.begin():
            reclaimed, dl2 = await claim_outbox_batch(session, batch_size=10, lease_timeout_sec=60)
        assert [r.id for r in reclaimed] == [pending_id, reclaim_id]
        assert dl2 == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_e2e_crud_outbox_relay_rabbitmq_worker_retrieval_within_5s(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    clean_rabbitmq_test_vhost: str,
) -> None:
    del migrated_test_db
    from app.knowledge.worker.service import KnowledgeIndexer

    await seed_standard_identities(ops_test_db_dsn)
    embeddings = FakeEmbeddings()
    reranker = FakeReranker()

    retrieval_app = create_retrieval_app(
        settings=make_retrieval_settings(knowledge_test_db_dsn, allow_eval_search_mode=True),
        embeddings=embeddings,
        reranker=reranker,
        open_db_pool=True,
    )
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
        batch_size=20,
        heartbeat_path=None,
    )
    indexer = KnowledgeIndexer(session_factory=create_session_factory(worker_engine), embeddings=embeddings)

    try:
        await upsert_consumer.start(QUEUE_UPSERT, indexer.handle_event, prefetch_count=1)
        await delete_consumer.start(QUEUE_DELETE, indexer.handle_event, prefetch_count=8)
        relay.start()

        async with retrieval_app.router.lifespan_context(retrieval_app):
            retrieval_http = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=retrieval_app),
                base_url="http://retrieval-test",
            )
            retrieval_client = RetrievalClient(
                base_url="http://retrieval-test",
                internal_api_token=INTERNAL_TOKEN,
                http_client=retrieval_http,
            )
            ops_app = create_app(
                settings=make_ops_settings(ops_test_db_dsn),
                retrieval_client=retrieval_client,
                open_db_pool=True,
                open_redis=False,
            )
            try:
                async with ops_app.router.lifespan_context(ops_app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=ops_app),
                        base_url="http://ops-test",
                    ) as ops_client:
                        # 1. OPERATOR guard on write endpoints (default EMP-001 is MEMBER -> 403)
                        member_write = await ops_client.post(
                            "/api/v1/posts",
                            json={"title": "무권한", "content": "거부", "category": "NOTICE", "dept_code": "GA"},
                        )
                        assert member_write.status_code == 403
                        assert member_write.json()["code"] == "operator_required"

                        unknown_user = await ops_client.post(
                            "/api/v1/policies",
                            json={"doc_code": "POL-NOAUTH", "title": "무인증", "content_md": "# 금지"},
                            headers={"X-User-Id": "unknown-user"},
                        )
                        assert unknown_user.status_code == 401

                        # 2. POST /api/v1/posts -> Outbox -> Relay -> RabbitMQ -> Worker -> Retrieval <= 5s
                        t0 = time.perf_counter()
                        create_resp = await ops_client.post(
                            "/api/v1/posts",
                            json={
                                "title": "신규 주차권 지원 안내",
                                "content": "방문자 주차권은 총무팀 데스크에서 하루 최대 3시간까지 발급됩니다.",
                                "category": "NOTICE",
                                "dept_code": "GA",
                            },
                            headers=OPERATOR_HEADERS,
                        )
                        assert create_resp.status_code == 201
                        post = create_resp.json()
                        post_id = post["id"]
                        assert post["version"] == 1
                        assert post["dept_code"] == "GA"
                        assert post["department_name"] == "총무팀"

                        async def _post_v1_searchable() -> Any:
                            res = await retrieval_client.search("방문자 주차권 3시간 발급")
                            return any(
                                it.source_key == str(post_id) and it.source_version == 1 and "3시간" in it.content
                                for it in res.items
                            )

                        await wait_until(_post_v1_searchable, timeout_sec=5.0, description="post v1 searchable")
                        assert (time.perf_counter() - t0) < 5.0

                        # Verify PUBLISHED outbox row cleared payload_json=NULL (TOAST prevention)
                        async with relay_pool.connection() as conn, conn.cursor() as cur:
                            await cur.execute(
                                """
                                SELECT status, payload_json IS NULL, published_at IS NOT NULL
                                FROM ops.domain_outbox
                                WHERE source_type = 'BOARD_POST' AND source_key = %s AND source_version = 1
                                """,
                                (str(post_id),),
                            )
                            assert await cur.fetchone() == ("PUBLISHED", True, True)

                        # Public GET /api/v1/posts filter
                        list_resp = await ops_client.get("/api/v1/posts", params={"category": "NOTICE"})
                        assert list_resp.status_code == 200
                        assert any(p["id"] == post_id for p in list_resp.json())

                        # 3. PUT stale version -> 409 (version_conflict), missing UUID -> 404 (not_found)
                        conflict_resp = await ops_client.put(
                            f"/api/v1/posts/{post_id}",
                            json={"title": "충돌", "content": "구버전", "category": "NOTICE", "version": 99},
                            headers=OPERATOR_HEADERS,
                        )
                        assert conflict_resp.status_code == 409
                        assert conflict_resp.json()["code"] == "version_conflict"

                        missing_resp = await ops_client.put(
                            f"/api/v1/posts/{new_uuidv7()}",
                            json={"title": "없음", "content": "없음", "category": "NOTICE", "version": 1},
                            headers=OPERATOR_HEADERS,
                        )
                        assert missing_resp.status_code == 404
                        assert missing_resp.json()["code"] == "not_found"

                        # 4. PUT valid version -> physical DELETE + INSERT replacement <= 5s
                        update_resp = await ops_client.put(
                            f"/api/v1/posts/{post_id}",
                            json={
                                "title": "신규 주차권 지원 개정 안내",
                                "content": "방문자 주차권은 총무팀 데스크에서 하루 최대 6시간으로 확대 발급됩니다.",
                                "category": "OPS",
                                "version": 1,
                            },
                            headers=OPERATOR_HEADERS,
                        )
                        assert update_resp.status_code == 200
                        assert update_resp.json()["version"] == 2

                        async def _post_v2_searchable() -> bool:
                            res = await retrieval_client.search("방문자 주차권 6시간 확대")
                            return any(
                                it.source_key == str(post_id) and it.source_version == 2 and "6시간" in it.content
                                for it in res.items
                            )

                        await wait_until(_post_v2_searchable, timeout_sec=5.0, description="post v2 physical replace")

                        async with worker_pool.connection() as conn, conn.cursor() as cur:
                            await cur.execute(
                                """
                                SELECT d.serving_status, d.serving_version, COUNT(c.id)
                                FROM knowledge.source_documents AS d
                                LEFT JOIN knowledge.rag_chunks AS c ON c.source_document_id = d.id
                                WHERE d.source_type = 'BOARD_POST' AND d.source_key = %s
                                GROUP BY d.serving_status, d.serving_version
                                """,
                                (str(post_id),),
                            )
                            assert await cur.fetchone() == ("ACTIVE", 2, 1)

                        # 5. DELETE /api/v1/posts/{id} -> async DELETE via rag.index.delete <= 5s + tombstone
                        del_t0 = time.perf_counter()
                        del_resp = await ops_client.delete(f"/api/v1/posts/{post_id}", headers=OPERATOR_HEADERS)
                        assert del_resp.status_code == 204
                        del_again = await ops_client.delete(f"/api/v1/posts/{post_id}", headers=OPERATOR_HEADERS)
                        assert del_again.status_code == 404

                        async def _post_deactivated() -> bool:
                            async with worker_pool.connection() as conn, conn.cursor() as cur:
                                await cur.execute(
                                    """
                                    SELECT serving_status, serving_version, serving_op_rank,
                                           serving_content_hash, raw_body, last_attempt_status
                                    FROM knowledge.source_documents
                                    WHERE source_type = 'BOARD_POST' AND source_key = %s
                                    """,
                                    (str(post_id),),
                                )
                                row = await cur.fetchone()
                                return row == ("DELETED", 2, 1, None, None, "SYNCED")

                        await wait_until(_post_deactivated, timeout_sec=5.0, description="post DELETE tombstone")
                        assert (time.perf_counter() - del_t0) < 5.0

                        # Verify DELETE outbox row stored NULL payload_json and NULL content_hash
                        async with relay_pool.connection() as conn, conn.cursor() as cur:
                            await cur.execute(
                                """
                                SELECT op_type, payload_json IS NULL, content_hash IS NULL, status
                                FROM ops.domain_outbox
                                WHERE source_type = 'BOARD_POST' AND source_key = %s AND op_type = 'DELETE'
                                """,
                                (str(post_id),),
                            )
                            assert await cur.fetchone() == ("DELETE", True, True, "PUBLISHED")

                        res_after_del = await retrieval_client.search("방문자 주차권 6시간 확대")
                        assert not any(it.source_key == str(post_id) for it in res_after_del.items)

                        # 6. Policy concurrent revisions, metadata-only revision, DELETE, & identical-body recreate
                        v1_pol = await ops_client.post(
                            "/api/v1/policies",
                            json={
                                "doc_code": "POL-REMOTE",
                                "title": "재택근무 규정 v1",
                                "content_md": "# 재택근무 규정 (POL-REMOTE)\n## 제1조\n주 1회 재택근무 허용.",
                                "effective_date": "2026-01-01",
                            },
                            headers=OPERATOR_HEADERS,
                        )
                        assert v1_pol.status_code == 201
                        assert v1_pol.json()["version"] == 1

                        rev_a, rev_b = await asyncio.gather(
                            ops_client.post(
                                "/api/v1/policies",
                                json={
                                    "doc_code": "POL-REMOTE",
                                    "title": "재택근무 규정 개정 A",
                                    "content_md": "# 재택근무 규정 (POL-REMOTE)\n## 제1조\n주 2회 재택근무 허용.",
                                    "effective_date": "2026-06-01",
                                },
                                headers=OPERATOR_HEADERS,
                            ),
                            ops_client.post(
                                "/api/v1/policies",
                                json={
                                    "doc_code": "POL-REMOTE",
                                    "title": "재택근무 규정 개정 B",
                                    "content_md": "# 재택근무 규정 (POL-REMOTE)\n## 제1조\n주 3회 하이브리드 원격근무 허용.",
                                    "effective_date": "2026-07-01",
                                },
                                headers=OPERATOR_HEADERS,
                            ),
                        )
                        assert rev_a.status_code == 201 and rev_b.status_code == 201
                        assert sorted([rev_a.json()["version"], rev_b.json()["version"]]) == [2, 3]

                        # Metadata-only revision (identical content_md as v3, new title & effective_date -> v4)
                        active_pols = (await ops_client.get("/api/v1/policies")).json()
                        v3_pol = next(p for p in active_pols if p["doc_code"] == "POL-REMOTE")
                        assert v3_pol["version"] == 3
                        same_body = v3_pol["content_md"]

                        v4_meta_rev = await ops_client.post(
                            "/api/v1/policies",
                            json={
                                "doc_code": "POL-REMOTE",
                                "title": "재택근무 규정 메타데이터 개정 v4",
                                "content_md": same_body,
                                "effective_date": "2026-12-31",
                            },
                            headers=OPERATOR_HEADERS,
                        )
                        assert v4_meta_rev.status_code == 201
                        assert v4_meta_rev.json()["version"] == 4

                        async def _policy_v4_metadata_indexed() -> bool:
                            async with worker_pool.connection() as conn, conn.cursor() as cur:
                                await cur.execute(
                                    """
                                    SELECT serving_version, title, metadata->>'effective_date'
                                    FROM knowledge.source_documents
                                    WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-REMOTE'
                                    """
                                )
                                return await cur.fetchone() == (
                                    4,
                                    "재택근무 규정 메타데이터 개정 v4",
                                    "2026-12-31",
                                )

                        await wait_until(
                            _policy_v4_metadata_indexed,
                            timeout_sec=5.0,
                            description="POLICY_DOC metadata-only revision v4 indexed",
                        )

                        # DELETE policy -> tombstone (v=4, rank=1, serving_status=DELETED, raw_body=NULL)
                        pol_del = await ops_client.delete("/api/v1/policies/POL-REMOTE", headers=OPERATOR_HEADERS)
                        assert pol_del.status_code == 204
                        pol_del_404 = await ops_client.delete("/api/v1/policies/POL-REMOTE", headers=OPERATOR_HEADERS)
                        assert pol_del_404.status_code == 404

                        async def _policy_deleted() -> bool:
                            async with worker_pool.connection() as conn, conn.cursor() as cur:
                                await cur.execute(
                                    """
                                    SELECT serving_status, serving_version, serving_op_rank, serving_content_hash, raw_body
                                    FROM knowledge.source_documents
                                    WHERE source_type = 'POLICY_DOC' AND source_key = 'POL-REMOTE'
                                    """
                                )
                                return await cur.fetchone() == ("DELETED", 4, 1, None, None)

                        await wait_until(_policy_deleted, timeout_sec=5.0, description="policy DELETE tombstone")

                        # Recreate policy with IDENTICAL body -> latest_version+1 = v5, NOT skipped!
                        v5_recreate = await ops_client.post(
                            "/api/v1/policies",
                            json={
                                "doc_code": "POL-REMOTE",
                                "title": "재택근무 규정 재제정 v5",
                                "content_md": same_body,
                                "effective_date": "2027-01-01",
                            },
                            headers=OPERATOR_HEADERS,
                        )
                        assert v5_recreate.status_code == 201
                        assert v5_recreate.json()["version"] == 5

                        async def _policy_v5_recreated() -> bool:
                            async with worker_pool.connection() as conn, conn.cursor() as cur:
                                await cur.execute(
                                    """
                                    SELECT d.serving_status, d.serving_version, COUNT(c.id)
                                    FROM knowledge.source_documents AS d
                                    JOIN knowledge.rag_chunks AS c ON c.source_document_id = d.id
                                    WHERE d.source_type = 'POLICY_DOC' AND d.source_key = 'POL-REMOTE'
                                    GROUP BY d.serving_status, d.serving_version
                                    """
                                )
                                row = await cur.fetchone()
                                return row is not None and row[0] == "ACTIVE" and row[1] == 5 and row[2] >= 1

                        await wait_until(
                            _policy_v5_recreated,
                            timeout_sec=5.0,
                            description="recreated policy v5 with identical body indexed",
                        )

                        # 7. BFF GET /api/v1/rag/sync-status merges ops outbox + knowledge serving/worker counts
                        bff_resp = await ops_client.get("/api/v1/rag/sync-status")
                        assert bff_resp.status_code == 200
                        bff = bff_resp.json()
                        assert bff["outbox_pending"] == 0
                        assert bff["outbox_publishing"] == 0
                        assert bff["outbox_dead_letter"] == 0
                        assert bff["knowledge_status"] == "ok"
                        assert bff["worker_counts"]["synced"] == 2
                        assert bff["worker_counts"]["failed"] == 0
                        assert bff["worker_counts"]["dead_letter"] == 0
                        assert bff["serving_counts"] == {"active": 1, "deleted": 1, "none": 0}
                        assert len(bff["recent_states"]) == 2
                        assert all("last_error" not in st for st in bff["recent_states"])

                        # 8. Console HTML includes BFF sync-status badge and ES module recovery hooks
                        html_resp = await ops_client.get("/")
                        assert html_resp.status_code == 200
                        assert "outbox-sync-badge" in html_resp.text
                        assert "/static/js/main.js" in html_resp.text

                        sync_js_resp = await ops_client.get("/static/js/views/sync.js")
                        assert sync_js_resp.status_code == 200
                        assert "knowledge_status" in sync_js_resp.text
                        assert "worker_counts" in sync_js_resp.text
            finally:
                await retrieval_http.aclose()
    finally:
        await relay.stop(drain_timeout_sec=5.0)
        await asyncio.gather(upsert_consumer.stop(), delete_consumer.stop(), return_exceptions=True)
        indexer.close()
        await publisher.close()
        await worker_engine.dispose()
        await relay_engine.dispose()
        await worker_pool.close()
        await relay_pool.close()


@pytest.mark.asyncio
async def test_payload_413_retrieval_401_403_503_bff_partial_failure_and_db_pool_exhausted_503(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
) -> None:
    del migrated_test_db
    await seed_standard_identities(ops_test_db_dsn)
    # 1. retrieval-service production fail-closed startup guards
    for bad_settings in (
        RetrievalSettings(
            app_env="production",
            allow_eval_search_mode=True,
            internal_api_token="prod-secret-token",
            litellm_master_key="prod-master-key",
        ),
        RetrievalSettings(
            app_env="production",
            allow_eval_search_mode=False,
            internal_api_token="dev-internal-token",
            litellm_master_key="prod-master-key",
        ),
        RetrievalSettings(
            app_env="production",
            allow_eval_search_mode=False,
            internal_api_token="prod-secret-token",
            litellm_master_key="dev-litellm-key",
        ),
    ):
        prod_app = create_retrieval_app(settings=bad_settings, open_db_pool=False)
        with pytest.raises(RuntimeError):
            async with prod_app.router.lifespan_context(prod_app):
                pass

    # 2. retrieval-service 401 auth, 403 eval mode guard (default ALLOW_EVAL_SEARCH_MODE=False), 503 ML error
    restricted_settings = make_retrieval_settings(knowledge_test_db_dsn, allow_eval_search_mode=False)
    assert RetrievalSettings(_env_file=None).allow_eval_search_mode is False

    flaky_emb = FakeEmbeddings()
    retrieval_app = create_retrieval_app(
        settings=restricted_settings,
        embeddings=flaky_emb,
        reranker=FakeReranker(),
        open_db_pool=True,
    )
    async with retrieval_app.router.lifespan_context(retrieval_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=retrieval_app),
            base_url="http://retrieval-test",
        ) as ret_client:
            assert (await ret_client.get("/health")).status_code == 200
            ready_r = await ret_client.get("/ready")
            assert ready_r.status_code == 200
            assert ready_r.json() == {"status": "ready", "knowledge_db": "ok"}

            # 401 without or with wrong Bearer token
            assert (await ret_client.post("/v1/search", json={"query": "경비"})).status_code == 401
            assert (
                await ret_client.post(
                    "/v1/search",
                    json={"query": "경비"},
                    headers={"Authorization": "Bearer wrong-token"},
                )
            ).status_code == 401
            assert (await ret_client.get("/v1/sync-status")).status_code == 401

            # 403 for non-hybrid modes when ALLOW_EVAL_SEARCH_MODE=false
            for disallowed in ("vector", "lexical"):
                r_403 = await ret_client.post(
                    "/v1/search",
                    json={"query": "경비", "mode": disallowed},
                    headers=INTERNAL_AUTH_HEADERS,
                )
                assert r_403.status_code == 403
                assert r_403.json()["code"] == "forbidden"

            # 200 for hybrid_rerank
            r_ok = await ret_client.post(
                "/v1/search",
                json={"query": "경비", "mode": "hybrid_rerank"},
                headers=INTERNAL_AUTH_HEADERS,
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["abstained"] is True

            # 503 on MLServiceUnavailableError
            flaky_emb.fail_with = MLServiceUnavailableError("infinity offline")
            r_503 = await ret_client.post(
                "/v1/search",
                json={"query": "경비", "mode": "hybrid_rerank"},
                headers=INTERNAL_AUTH_HEADERS,
            )
            assert r_503.status_code == 503
            assert r_503.headers["retry-after"] == "5"
            assert r_503.json()["code"] == "ml_service_unavailable"

    # 3. Ops API: >200KiB UTF-8 returns 413 (not 422!), BFF partial failure returns knowledge_status="unavailable",
    #    and DB pool exhaustion returns 503 (db_pool_exhausted)
    def _failing_retrieval_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("retrieval-service unreachable", request=request)

    broken_retrieval_http = httpx.AsyncClient(transport=httpx.MockTransport(_failing_retrieval_handler))
    broken_retrieval_client = RetrievalClient(
        base_url="http://retrieval-down:8002",
        internal_api_token=INTERNAL_TOKEN,
        http_client=broken_retrieval_http,
    )
    ops_app = create_app(
        settings=make_ops_settings(ops_test_db_dsn),
        retrieval_client=broken_retrieval_client,
        open_db_pool=True,
        open_redis=False,
    )
    try:
        async with ops_app.router.lifespan_context(ops_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ops_app),
                base_url="http://ops-test",
            ) as ops_client:
                # 70,000 Korean chars = 210,000 UTF-8 bytes > 204,800 bytes (< 204,800 chars -> must hit 413, not 422!)
                oversize_korean = "가" * 70_000
                assert len(oversize_korean) < 204_800
                assert len(oversize_korean.encode("utf-8")) > 204_800

                post_413 = await ops_client.post(
                    "/api/v1/posts",
                    json={"title": "대용량 글", "content": oversize_korean, "category": "NOTICE", "dept_code": "GA"},
                    headers=OPERATOR_HEADERS,
                )
                assert post_413.status_code == 413
                assert post_413.json()["code"] == "payload_too_large"

                pol_413 = await ops_client.post(
                    "/api/v1/policies",
                    json={"doc_code": "POL-BIG", "title": "대용량 규정", "content_md": oversize_korean},
                    headers=OPERATOR_HEADERS,
                )
                assert pol_413.status_code == 413
                assert pol_413.json()["code"] == "payload_too_large"

                # Verify pre-check / rollback: 0 rows in board_posts, policies, policy_revisions, and domain_outbox!
                async with ops_app.state.runtime.ops_engine.connect() as conn:
                    assert (await conn.execute(sa_text("SELECT COUNT(*) FROM ops.board_posts"))).scalar_one() == 0
                    assert (await conn.execute(sa_text("SELECT COUNT(*) FROM ops.policies"))).scalar_one() == 0
                    assert (await conn.execute(sa_text("SELECT COUNT(*) FROM ops.policy_revisions"))).scalar_one() == 0
                    assert (await conn.execute(sa_text("SELECT COUNT(*) FROM ops.domain_outbox"))).scalar_one() == 0

                # Create 1 normal post so PUT >200KiB -> 413 and BFF outbox_pending=1 can both be verified
                ok_post = await ops_client.post(
                    "/api/v1/posts",
                    json={"title": "정상 글", "content": "정상 본문", "category": "NOTICE", "dept_code": "GA"},
                    headers=OPERATOR_HEADERS,
                )
                assert ok_post.status_code == 201
                ok_post_id = ok_post.json()["id"]

                put_413 = await ops_client.put(
                    f"/api/v1/posts/{ok_post_id}",
                    json={"title": "대용량 수정", "content": oversize_korean, "category": "NOTICE", "version": 1},
                    headers=OPERATOR_HEADERS,
                )
                assert put_413.status_code == 413
                assert put_413.json()["code"] == "payload_too_large"

                # BFF partial failure when retrieval-service is down
                bff_down = await ops_client.get("/api/v1/rag/sync-status")
                assert bff_down.status_code == 200
                bff_payload = bff_down.json()
                assert bff_payload["outbox_pending"] == 1
                assert bff_payload["outbox_publishing"] == 0
                assert bff_payload["outbox_dead_letter"] == 0
                assert bff_payload["knowledge_status"] == "unavailable"
                assert bff_payload["worker_counts"] is None
                assert bff_payload["serving_counts"] is None
                assert bff_payload["recent_states"] == []

                # DB pool exhaustion -> 503 (code="db_pool_exhausted", Retry-After: 5) + metric increment
                tiny_engine = create_async_pg_engine(
                    ops_test_db_dsn,
                    pool_size=1,
                    max_overflow=0,
                    pool_timeout=0.2,
                )
                tiny_sf = create_session_factory(tiny_engine)
                orig_sf = ops_app.state.runtime.ops_session_factory
                ops_app.state.runtime.ops_session_factory = tiny_sf
                try:
                    async with tiny_engine.connect():
                        exhausted_resp = await ops_client.get("/api/v1/posts")
                    assert exhausted_resp.status_code == 503
                    assert exhausted_resp.headers["retry-after"] == "5"
                    assert exhausted_resp.json()["code"] == "db_pool_exhausted"

                    metrics_text = (await ops_client.get("/metrics")).text
                    assert "api_db_pool_exhausted_total 1.0" in metrics_text
                finally:
                    ops_app.state.runtime.ops_session_factory = orig_sf
                    await tiny_engine.dispose()
    finally:
        await broken_retrieval_http.aclose()


@pytest.mark.asyncio
async def test_seed_wait_helper_succeeds_on_synced_and_fails_fast_on_dlq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses_ok = iter(
        [
            {
                "outbox_pending": 5,
                "outbox_publishing": 1,
                "outbox_dead_letter": 0,
                "knowledge_status": "ok",
                "worker_counts": {"synced": 12, "failed": 0, "dead_letter": 0},
                "serving_counts": {"active": 12, "deleted": 0, "none": 0},
                "recent_states": [],
            },
            {
                "outbox_pending": 0,
                "outbox_publishing": 0,
                "outbox_dead_letter": 0,
                "knowledge_status": "ok",
                "worker_counts": {"synced": 18, "failed": 0, "dead_letter": 0},
                "serving_counts": {"active": 18, "deleted": 0, "none": 0},
                "recent_states": [],
            },
        ]
    )

    def _ok_transport(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses_ok))

    orig_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **_kwargs: orig_async_client(transport=httpx.MockTransport(_ok_transport)),
    )
    res = await wait_for_sync_completion(
        api_url="http://mock-api:8000",
        expected_doc_count=18,
        timeout_sec=5.0,
        poll_interval_sec=0.01,
    )
    assert res["serving_counts"]["active"] == 18

    def _dlq_transport(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "outbox_pending": 0,
                "outbox_publishing": 0,
                "outbox_dead_letter": 0,
                "knowledge_status": "ok",
                "worker_counts": {"synced": 17, "failed": 0, "dead_letter": 1},
                "serving_counts": {"active": 17, "deleted": 0, "none": 1},
                "recent_states": [],
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **_kwargs: orig_async_client(transport=httpx.MockTransport(_dlq_transport)),
    )
    with pytest.raises(RuntimeError, match="Dead-letter detected"):
        await wait_for_sync_completion(
            api_url="http://mock-api:8000",
            expected_doc_count=18,
            timeout_sec=5.0,
            poll_interval_sec=0.01,
        )
