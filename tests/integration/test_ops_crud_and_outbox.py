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
            dept_codes = [d["dept_code"] for d in depts_resp.json()["items"]]
            assert dept_codes == ["BACKEND", "GA", "NEW_BIZ"]
            assert "LEGACY" not in dept_codes

            # GET /api/v1/users/me + GET /api/v1/users (local): switching_enabled=True, non-employee & terminated unified
            me_resp = await client.get("/api/v1/users/me", headers=MEMBER_HEADERS)
            assert me_resp.status_code == 200
            me_body = me_resp.json()
            assert me_body["switching_enabled"] is True
            assert me_body["user_key"] == "EMP-001"
            assert me_body["actor_role"] == "MEMBER"
            assert me_body["has_employee_profile"] is True
            assert me_body["dept_code"] == "BACKEND"

            users_resp = await client.get("/api/v1/users", headers=MEMBER_HEADERS)
            assert users_resp.status_code == 200
            users_body = users_resp.json()
            assert set(users_body.keys()) == {"items"}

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
            assert created.headers.get("location") == f"/api/v1/posts/{post_body['id']}"
            assert UUID(post_body["id"]).version == 7
            assert post_body["dept_code"] == "GA"
            assert post_body["department_name"] == "총무팀"
            assert post_body["deleted_at"] is None
            assert "seed_key" not in post_body and "is_deleted" not in post_body

            single_post = await client.get(f"/api/v1/posts/{post_body['id']}")
            assert single_post.status_code == 200
            assert single_post.json()["id"] == post_body["id"]
            assert (await client.get(f"/api/v1/posts/{new_uuidv7()}")).status_code == 404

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

            orig_bump_policy = policies_service.bump_existing_policy_version
            race_arrived = 0
            race_release = asyncio.Event()

            async def _synchronized_bump_policy(
                session: Any,
                *,
                doc_code: str,
                actor_user_id: UUID,
            ) -> Any:
                nonlocal race_arrived
                bumped = await orig_bump_policy(session, doc_code=doc_code, actor_user_id=actor_user_id)
                if doc_code == "POL-RACE" and bumped is None:
                    race_arrived += 1
                    if race_arrived >= 2:
                        race_release.set()
                    await asyncio.wait_for(race_release.wait(), timeout=5.0)
                return bumped

            monkeypatch.setattr(policies_service, "bump_existing_policy_version", _synchronized_bump_policy)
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
                monkeypatch.setattr(policies_service, "bump_existing_policy_version", orig_bump_policy)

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
                json={"doc_code": "POL-RACE", "title": "재활성화 v3", "content_md": "# v3", "expected_version": 0},
                headers=OPERATOR_HEADERS,
            )
            assert v3.status_code == 201
            assert v3.headers.get("location") == "/api/v1/policies/POL-RACE"
            assert v3.json()["version"] == 3
            assert v3.json()["id"] == winner_body["id"]

            # expected_version=0 on active policy -> 409; stale expected_version -> 409; valid expected_version -> 201
            dup_create = await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-RACE", "title": "중복", "content_md": "# dup", "expected_version": 0},
                headers=OPERATOR_HEADERS,
            )
            assert dup_create.status_code == 409
            assert dup_create.json()["code"] == "version_conflict"

            stale_rev = await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-RACE", "title": "충돌", "content_md": "# stale", "expected_version": 1},
                headers=OPERATOR_HEADERS,
            )
            assert stale_rev.status_code == 409
            assert stale_rev.json()["code"] == "version_conflict"

            single_pol = await client.get("/api/v1/policies/POL-RACE")
            assert single_pol.status_code == 200
            assert single_pol.json()["version"] == 3

            listed_page = (await client.get("/api/v1/policies", params={"page": 1, "size": 10})).json()
            assert listed_page["page"] == 1
            assert listed_page["size"] == 10
            assert listed_page["total_items"] >= 1
            pol_race = next(item for item in listed_page["items"] if item["doc_code"] == "POL-RACE")
            assert pol_race["version"] == 3
            assert pol_race["title"] == "재활성화 v3"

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
            assert (await prod_client.get("/api/v1/users/me")).status_code == 401
            assert (await prod_client.get("/api/v1/users")).status_code == 401
            assert (await prod_client.get("/api/v1/departments")).status_code == 401

            prod_me = await prod_client.get("/api/v1/users/me", headers=MEMBER_HEADERS)
            assert prod_me.status_code == 200
            prod_me_body = prod_me.json()
            assert prod_me_body["switching_enabled"] is False
            assert prod_me_body["user_key"] == "EMP-001"
            assert prod_me_body["actor_role"] == "MEMBER"

            prod_users = await prod_client.get("/api/v1/users", headers=MEMBER_HEADERS)
            assert prod_users.status_code == 200
            assert prod_users.json() == {"items": []}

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

                        # Public GET /api/v1/posts filter + pagination
                        list_resp = await ops_client.get(
                            "/api/v1/posts", params={"category": "NOTICE", "page": 1, "size": 10}
                        )
                        assert list_resp.status_code == 200
                        list_body = list_resp.json()
                        assert list_body["total_items"] >= 1
                        assert any(p["id"] == post_id for p in list_body["items"])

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
                        active_pols = (await ops_client.get("/api/v1/policies")).json()["items"]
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
                        assert len(bff["items"]) == 2
                        assert bff["total_items"] == 2
                        assert bff["total_pages"] == 1
                        assert bff["has_next"] is False
                        assert bff["has_prev"] is False
                        assert all("last_error" not in st for st in bff["items"])

                        bff_page1 = (
                            await ops_client.get("/api/v1/rag/sync-status", params={"page": 1, "size": 1})
                        ).json()
                        assert len(bff_page1["items"]) == 1
                        assert bff_page1["total_items"] == 2
                        assert bff_page1["total_pages"] == 2
                        assert bff_page1["has_next"] is True
                        bff_issues = (
                            await ops_client.get(
                                "/api/v1/rag/sync-status", params={"status": "issues", "page": 1, "size": 10}
                            )
                        ).json()
                        assert bff_issues["items"] == []
                        assert bff_issues["total_items"] == 0

                        # 8. FastAPI no longer serves legacy static console (delegated to Next.js web:3000)
                        root_resp = await ops_client.get("/")
                        assert root_resp.status_code == 404
                        assert root_resp.headers["content-type"].startswith("application/problem+json")
                        assert root_resp.json()["code"] == "not_found"

                        legacy_static_resp = await ops_client.get("/static/js/views/sync.js")
                        assert legacy_static_resp.status_code == 404
                        assert legacy_static_resp.headers["content-type"].startswith("application/problem+json")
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
                assert bff_payload["items"] == []
                assert bff_payload["total_items"] == 0
                assert bff_payload["total_pages"] == 0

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
                "items": [],
                "page": 1,
                "size": 20,
                "total_items": 0,
                "total_pages": 0,
                "has_next": False,
                "has_prev": False,
            },
            {
                "outbox_pending": 0,
                "outbox_publishing": 0,
                "outbox_dead_letter": 0,
                "knowledge_status": "ok",
                "worker_counts": {"synced": 18, "failed": 0, "dead_letter": 0},
                "serving_counts": {"active": 18, "deleted": 0, "none": 0},
                "items": [],
                "page": 1,
                "size": 20,
                "total_items": 0,
                "total_pages": 0,
                "has_next": False,
                "has_prev": False,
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
                "items": [],
                "page": 1,
                "size": 20,
                "total_items": 0,
                "total_pages": 0,
                "has_next": False,
                "has_prev": False,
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


async def _fetch_outbox_events(
    ops_dsn: str,
    *,
    source_type: str,
    source_key: str,
) -> list[tuple[int, str]]:
    async with (
        await psycopg.AsyncConnection.connect(ops_dsn, autocommit=True, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT source_version, op_type
            FROM ops.domain_outbox
            WHERE source_type = %s AND source_key = %s
            ORDER BY id ASC
            """,
            (source_type, source_key),
        )
        return [(int(row[0]), str(row[1])) for row in await cur.fetchall()]


@pytest.mark.asyncio
async def test_post_update_lock_reduction_nonblocking_and_deterministic_races(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """게시글 PUT의 FOR UPDATE 제거 후 실패 요청 무락 거절과 PUT-PUT/PUT-DELETE 양방향 경합 정합을 검증한다."""
    del migrated_test_db
    from app.ops.api.posts import service as posts_service

    await seed_standard_identities(ops_test_db_dsn)
    ops_app = create_app(
        settings=make_ops_settings(ops_test_db_dsn),
        open_db_pool=True,
        open_redis=False,
    )
    async with (
        ops_app.router.lifespan_context(ops_app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=ops_app), base_url="http://ops-test") as client,
    ):
        created = await client.post(
            "/api/v1/posts",
            json={"title": "무락 검증 글", "content": "초기 본문", "category": "NOTICE", "dept_code": "GA"},
            headers=OPERATOR_HEADERS,
        )
        assert created.status_code == 201
        post_id = created.json()["id"]

        # 1. 별도 커넥션이 해당 행에 미커밋 FOR UPDATE를 점유한 상태에서 409/422는 무락 즉시 반환, 유효 PUT은 블로킹
        async with await psycopg.AsyncConnection.connect(
            ops_test_db_dsn, autocommit=False, prepare_threshold=None
        ) as holder_conn:
            async with holder_conn.cursor() as cur:
                await cur.execute("SELECT 1 FROM ops.board_posts WHERE id = %s FOR UPDATE", (post_id,))
                assert await cur.fetchone() == (1,)

            stale_resp = await asyncio.wait_for(
                client.put(
                    f"/api/v1/posts/{post_id}",
                    json={"title": "구버전", "content": "거부", "category": "NOTICE", "version": 99},
                    headers=OPERATOR_HEADERS,
                ),
                timeout=1.0,
            )
            assert stale_resp.status_code == 409
            assert stale_resp.json()["code"] == "version_conflict"

            bad_dept_resp = await asyncio.wait_for(
                client.put(
                    f"/api/v1/posts/{post_id}",
                    json={
                        "title": "비활성 부서",
                        "content": "거부",
                        "category": "NOTICE",
                        "dept_code": "LEGACY",
                        "version": 1,
                    },
                    headers=OPERATOR_HEADERS,
                ),
                timeout=1.0,
            )
            assert bad_dept_resp.status_code == 422
            assert bad_dept_resp.json()["code"] == "invalid_department"

            valid_put_task = asyncio.create_task(
                client.put(
                    f"/api/v1/posts/{post_id}",
                    json={"title": "정상 수정 v2", "content": "본문 v2", "category": "OPS", "version": 1},
                    headers=OPERATOR_HEADERS,
                )
            )
            await asyncio.sleep(0.15)
            assert not valid_put_task.done()
            await holder_conn.commit()

            valid_resp = await asyncio.wait_for(valid_put_task, timeout=5.0)
            assert valid_resp.status_code == 200
            assert valid_resp.json()["version"] == 2

        # 2. 결정론적 PUT(v2) vs PUT(v2) 경합: [200(v3), 409 version_conflict] + 아웃박스 v3 단 1건
        orig_fetch_post = posts_service.fetch_active_post
        put_arrived = 0
        put_barrier = asyncio.Event()

        async def _barrier_fetch_post(session: Any, pid: UUID) -> Any:
            nonlocal put_arrived
            snap = await orig_fetch_post(session, pid)
            if str(pid) == post_id:
                put_arrived += 1
                if put_arrived >= 2:
                    put_barrier.set()
                await asyncio.wait_for(put_barrier.wait(), timeout=5.0)
            return snap

        monkeypatch.setattr(posts_service, "fetch_active_post", _barrier_fetch_post)
        try:
            r1, r2 = await asyncio.gather(
                client.put(
                    f"/api/v1/posts/{post_id}",
                    json={"title": "경합 A", "content": "본문 A", "category": "OPS", "version": 2},
                    headers=OPERATOR_HEADERS,
                ),
                client.put(
                    f"/api/v1/posts/{post_id}",
                    json={"title": "경합 B", "content": "본문 B", "category": "OPS", "version": 2},
                    headers=OPS_CONSOLE_HEADERS,
                ),
            )
        finally:
            monkeypatch.setattr(posts_service, "fetch_active_post", orig_fetch_post)

        assert sorted([r1.status_code, r2.status_code]) == [200, 409]
        winner = r1 if r1.status_code == 200 else r2
        loser = r2 if r1.status_code == 200 else r1
        assert winner.json()["version"] == 3
        assert loser.json()["code"] == "version_conflict"
        assert (await _fetch_outbox_events(ops_test_db_dsn, source_type="BOARD_POST", source_key=post_id)) == [
            (1, "UPSERT"),
            (2, "UPSERT"),
            (3, "UPSERT"),
        ]

        # 3. PUT vs DELETE 방향 A: PUT 조회 직후 DELETE 선커밋 -> PUT 404, (v2, UPSERT) 미발행
        post_del_first = (
            await client.post(
                "/api/v1/posts",
                json={"title": "삭제 선행 글", "content": "본문", "category": "NOTICE", "dept_code": "GA"},
                headers=OPERATOR_HEADERS,
            )
        ).json()["id"]
        put_read_done = asyncio.Event()
        delete_committed = asyncio.Event()

        async def _pause_after_fetch(session: Any, pid: UUID) -> Any:
            snap = await orig_fetch_post(session, pid)
            if str(pid) == post_del_first:
                put_read_done.set()
                await asyncio.wait_for(delete_committed.wait(), timeout=5.0)
            return snap

        monkeypatch.setattr(posts_service, "fetch_active_post", _pause_after_fetch)
        try:
            put_task = asyncio.create_task(
                client.put(
                    f"/api/v1/posts/{post_del_first}",
                    json={"title": "뒤늦은 수정", "content": "본문2", "category": "NOTICE", "version": 1},
                    headers=OPERATOR_HEADERS,
                )
            )
            await asyncio.wait_for(put_read_done.wait(), timeout=5.0)
            del_resp = await client.delete(f"/api/v1/posts/{post_del_first}", headers=OPERATOR_HEADERS)
            assert del_resp.status_code == 204
            delete_committed.set()
            put_after_del = await asyncio.wait_for(put_task, timeout=5.0)
        finally:
            monkeypatch.setattr(posts_service, "fetch_active_post", orig_fetch_post)

        assert put_after_del.status_code == 404
        assert put_after_del.json()["code"] == "not_found"
        assert (await _fetch_outbox_events(ops_test_db_dsn, source_type="BOARD_POST", source_key=post_del_first)) == [
            (1, "UPSERT"),
            (1, "DELETE"),
        ]

        # 4. PUT vs DELETE 방향 B: PUT UPDATE 락 점유 중 DELETE 진입 -> EPQ로 v2 확인 후 (v2, DELETE) 발행
        post_put_first = (
            await client.post(
                "/api/v1/posts",
                json={"title": "수정 선행 글", "content": "본문", "category": "NOTICE", "dept_code": "GA"},
                headers=OPERATOR_HEADERS,
            )
        ).json()["id"]
        orig_update_row = posts_service.update_post_row
        put_updated = asyncio.Event()
        release_put_commit = asyncio.Event()

        async def _pause_after_update(session: Any, **kwargs: Any) -> Any:
            updated = await orig_update_row(session, **kwargs)
            if str(kwargs["post_id"]) == post_put_first:
                put_updated.set()
                await asyncio.wait_for(release_put_commit.wait(), timeout=5.0)
            return updated

        monkeypatch.setattr(posts_service, "update_post_row", _pause_after_update)
        try:
            put_first_task = asyncio.create_task(
                client.put(
                    f"/api/v1/posts/{post_put_first}",
                    json={"title": "선행 수정 v2", "content": "본문 v2", "category": "OPS", "version": 1},
                    headers=OPERATOR_HEADERS,
                )
            )
            await asyncio.wait_for(put_updated.wait(), timeout=5.0)
            del_waiting_task = asyncio.create_task(
                client.delete(f"/api/v1/posts/{post_put_first}", headers=OPERATOR_HEADERS)
            )
            await asyncio.sleep(0.15)
            assert not del_waiting_task.done()
            release_put_commit.set()

            put_first_resp, del_second_resp = await asyncio.gather(put_first_task, del_waiting_task)
        finally:
            monkeypatch.setattr(posts_service, "update_post_row", orig_update_row)

        assert put_first_resp.status_code == 200
        assert put_first_resp.json()["version"] == 2
        assert del_second_resp.status_code == 204
        assert (await _fetch_outbox_events(ops_test_db_dsn, source_type="BOARD_POST", source_key=post_put_first)) == [
            (1, "UPSERT"),
            (2, "UPSERT"),
            (2, "DELETE"),
        ]


@pytest.mark.asyncio
async def test_policy_lock_reduction_nonblocking_delete_and_bidirectional_races(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """규정 비활성 행 무락 DELETE(404)와 POST-DELETE 양방향 EPQ·아웃박스 워터마크·조회 정합을 검증한다."""
    del migrated_test_db
    from app.ops.api.policies import service as policies_service

    await seed_standard_identities(ops_test_db_dsn)
    ops_app = create_app(
        settings=make_ops_settings(ops_test_db_dsn),
        open_db_pool=True,
        open_redis=False,
    )
    async with (
        ops_app.router.lifespan_context(ops_app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=ops_app), base_url="http://ops-test") as client,
    ):
        # 1. 비활성 규정 행에 별도 커넥션 FOR UPDATE 점유 중 DELETE는 무락 404 즉시 반환, 활성 규정은 블로킹
        create_pol = await client.post(
            "/api/v1/policies",
            json={"doc_code": "POL-LOCK-NONBLOCK", "title": "v1", "content_md": "# v1"},
            headers=OPERATOR_HEADERS,
        )
        assert create_pol.status_code == 201
        assert (await client.delete("/api/v1/policies/POL-LOCK-NONBLOCK", headers=OPERATOR_HEADERS)).status_code == 204

        async with await psycopg.AsyncConnection.connect(
            ops_test_db_dsn, autocommit=False, prepare_threshold=None
        ) as holder_conn:
            async with holder_conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM ops.policies WHERE doc_code = 'POL-LOCK-NONBLOCK' FOR UPDATE",
                )
                assert await cur.fetchone() == (1,)

            inactive_del = await asyncio.wait_for(
                client.delete("/api/v1/policies/POL-LOCK-NONBLOCK", headers=OPERATOR_HEADERS),
                timeout=1.0,
            )
            assert inactive_del.status_code == 404
            await holder_conn.commit()

        # 재활성화 v2 후 GET /api/v1/policies 및 DB 헤더-리비전 버전 일치 확인 (오프바이원 방지)
        reactivated = await client.post(
            "/api/v1/policies",
            json={"doc_code": "POL-LOCK-NONBLOCK", "title": "재활성화 v2", "content_md": "# v2"},
            headers=OPERATOR_HEADERS,
        )
        assert reactivated.status_code == 201
        assert reactivated.json()["version"] == 2

        listed = (await client.get("/api/v1/policies")).json()["items"]
        matched = next(item for item in listed if item["doc_code"] == "POL-LOCK-NONBLOCK")
        assert matched["version"] == 2
        assert matched["title"] == "재활성화 v2"

        # 대조군: 활성 규정 행에 FOR UPDATE 점유 중 DELETE는 커밋 전까지 블로킹 후 204
        async with await psycopg.AsyncConnection.connect(
            ops_test_db_dsn, autocommit=False, prepare_threshold=None
        ) as active_holder:
            async with active_holder.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM ops.policies WHERE doc_code = 'POL-LOCK-NONBLOCK' FOR UPDATE",
                )
                assert await cur.fetchone() == (1,)

            active_del_task = asyncio.create_task(
                client.delete("/api/v1/policies/POL-LOCK-NONBLOCK", headers=OPERATOR_HEADERS)
            )
            await asyncio.sleep(0.15)
            assert not active_del_task.done()
            await active_holder.commit()

            active_del_resp = await asyncio.wait_for(active_del_task, timeout=5.0)
            assert active_del_resp.status_code == 204

        # 2. POST vs DELETE 방향 A: POST가 v1->v2 락 점유 중 DELETE 진입 -> EPQ로 v2 확인 후 (v2, DELETE) 발행
        assert (
            await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-PD-A", "title": "v1", "content_md": "# v1"},
                headers=OPERATOR_HEADERS,
            )
        ).status_code == 201

        orig_bump = policies_service.bump_existing_policy_version
        post_bumped = asyncio.Event()
        release_post = asyncio.Event()

        async def _pause_after_bump(session: Any, *, doc_code: str, actor_user_id: UUID) -> Any:
            bumped = await orig_bump(session, doc_code=doc_code, actor_user_id=actor_user_id)
            if doc_code == "POL-PD-A" and bumped is not None:
                post_bumped.set()
                await asyncio.wait_for(release_post.wait(), timeout=5.0)
            return bumped

        monkeypatch.setattr(policies_service, "bump_existing_policy_version", _pause_after_bump)
        try:
            rev_task = asyncio.create_task(
                client.post(
                    "/api/v1/policies",
                    json={"doc_code": "POL-PD-A", "title": "v2", "content_md": "# v2"},
                    headers=OPERATOR_HEADERS,
                )
            )
            await asyncio.wait_for(post_bumped.wait(), timeout=5.0)
            del_task = asyncio.create_task(client.delete("/api/v1/policies/POL-PD-A", headers=OPERATOR_HEADERS))
            await asyncio.sleep(0.15)
            assert not del_task.done()
            release_post.set()
            rev_resp, del_resp = await asyncio.gather(rev_task, del_task)
        finally:
            monkeypatch.setattr(policies_service, "bump_existing_policy_version", orig_bump)

        assert rev_resp.status_code == 201 and rev_resp.json()["version"] == 2
        assert del_resp.status_code == 204
        assert (await _fetch_outbox_events(ops_test_db_dsn, source_type="POLICY_DOC", source_key="POL-PD-A")) == [
            (1, "UPSERT"),
            (2, "UPSERT"),
            (2, "DELETE"),
        ]

        # 3. POST vs DELETE 방향 B: DELETE가 v1 락 점유 중 POST 진입 -> DELETE 커밋 후 POST가 v2 재활성화
        assert (
            await client.post(
                "/api/v1/policies",
                json={"doc_code": "POL-PD-B", "title": "v1", "content_md": "# v1"},
                headers=OPERATOR_HEADERS,
            )
        ).status_code == 201

        orig_lock_active = policies_service.lock_active_policy_by_code
        del_locked = asyncio.Event()
        release_del = asyncio.Event()

        async def _pause_after_lock(session: Any, doc_code: str) -> Any:
            locked = await orig_lock_active(session, doc_code)
            if doc_code == "POL-PD-B" and locked is not None:
                del_locked.set()
                await asyncio.wait_for(release_del.wait(), timeout=5.0)
            return locked

        monkeypatch.setattr(policies_service, "lock_active_policy_by_code", _pause_after_lock)
        try:
            del_first_task = asyncio.create_task(client.delete("/api/v1/policies/POL-PD-B", headers=OPERATOR_HEADERS))
            await asyncio.wait_for(del_locked.wait(), timeout=5.0)
            post_second_task = asyncio.create_task(
                client.post(
                    "/api/v1/policies",
                    json={"doc_code": "POL-PD-B", "title": "재활성화 v2", "content_md": "# v2"},
                    headers=OPERATOR_HEADERS,
                )
            )
            await asyncio.sleep(0.15)
            assert not post_second_task.done()
            release_del.set()
            del_first_resp, post_second_resp = await asyncio.gather(del_first_task, post_second_task)
        finally:
            monkeypatch.setattr(policies_service, "lock_active_policy_by_code", orig_lock_active)

        assert del_first_resp.status_code == 204
        assert post_second_resp.status_code == 201 and post_second_resp.json()["version"] == 2
        listed_after = (await client.get("/api/v1/policies")).json()["items"]
        pol_b = next(item for item in listed_after if item["doc_code"] == "POL-PD-B")
        assert pol_b["version"] == 2 and pol_b["title"] == "재활성화 v2"
        assert (await _fetch_outbox_events(ops_test_db_dsn, source_type="POLICY_DOC", source_key="POL-PD-B")) == [
            (1, "UPSERT"),
            (1, "DELETE"),
            (2, "UPSERT"),
        ]
