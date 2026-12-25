from __future__ import annotations

import httpx
import psycopg
import pytest
from pgvector import HalfVector
from psycopg import errors

from app.ops.api.infra.locks import LockLease, RedisThreadLock
from app.ops.common.config import OpsSettings
from app.shared.contracts.ids import new_uuidv7
from app.shared.db.pool import (
    check_db_health,
    create_knowledge_pool,
    create_langgraph_pool,
    create_ops_pool,
)
from migrations.runner import apply_migrations


@pytest.mark.asyncio
async def test_schemas_extensions_tables_and_partial_indexes(
    migrated_test_db: str,
    migration_test_db_dsn: str,
    knowledge_test_db_dsn: str,
) -> None:
    del migrated_test_db
    async with (
        await psycopg.AsyncConnection.connect(migration_test_db_dsn, prepare_threshold=None) as su_conn,
        su_conn.cursor() as su_cur,
    ):
        await su_cur.execute("SHOW shared_preload_libraries")
        shared_preload = (await su_cur.fetchone())[0]
        assert "pg_bigm" in [lib.strip() for lib in shared_preload.split(",")]

        await su_cur.execute("SHOW max_connections")
        assert (await su_cur.fetchone())[0] == "50"
        await su_cur.execute("SHOW shared_buffers")
        assert (await su_cur.fetchone())[0] == "128MB"
        await su_cur.execute("SHOW work_mem")
        assert (await su_cur.fetchone())[0] == "4MB"
        await su_cur.execute("SHOW maintenance_work_mem")
        assert (await su_cur.fetchone())[0] == "32MB"
        await su_cur.execute("SHOW autovacuum_work_mem")
        assert (await su_cur.fetchone())[0] == "32MB"
        await su_cur.execute("SHOW autovacuum_max_workers")
        assert (await su_cur.fetchone())[0] == "2"

        # Verify extensions are installed specifically inside the `extensions` schema
        await su_cur.execute(
            """
            SELECT e.extname, n.nspname
            FROM pg_extension e
            JOIN pg_namespace n ON n.oid = e.extnamespace
            WHERE e.extname IN ('vector', 'pg_bigm')
            """
        )
        ext_map = dict(await su_cur.fetchall())
        assert ext_map == {"vector": "extensions", "pg_bigm": "extensions"}

        # Verify ops schema tables (9 domain + migration + LangGraph Saver)
        await su_cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'ops' AND table_type = 'BASE TABLE'
            """
        )
        ops_tables = {row[0] for row in await su_cur.fetchall()}
        assert {
            "departments",
            "employees",
            "users",
            "board_posts",
            "policies",
            "policy_revisions",
            "domain_outbox",
            "chat_threads",
            "chat_audit_logs",
            "alembic_version",
            "checkpoints",
            "checkpoint_blobs",
            "checkpoint_writes",
        }.issubset(ops_tables)
        assert "policy_docs" not in ops_tables

        # Verify knowledge schema tables (2 tables, no views)
        await su_cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'knowledge' AND table_type = 'BASE TABLE'
            """
        )
        knowledge_tables = {row[0] for row in await su_cur.fetchall()}
        assert knowledge_tables == {"source_documents", "rag_chunks"}

        await su_cur.execute(
            """
            SELECT table_name
            FROM information_schema.views
            WHERE table_schema = 'knowledge'
            """
        )
        assert await su_cur.fetchall() == []

        # Verify partial and specialized indexes across both schemas
        await su_cur.execute(
            """
            SELECT schemaname, indexname
            FROM pg_indexes
            WHERE schemaname IN ('ops', 'knowledge')
            """
        )
        indexes = {(row[0], row[1]) for row in await su_cur.fetchall()}
        assert {
            ("ops", "uq_departments_active_name"),
            ("ops", "idx_employees_department_id"),
            ("ops", "idx_board_posts_active_id"),
            ("ops", "idx_board_posts_active_category_id"),
            ("ops", "idx_board_posts_department_id"),
            ("ops", "idx_policies_active_doc_code"),
            ("ops", "idx_domain_outbox_claimable"),
            ("ops", "idx_domain_outbox_dead_letter"),
            ("ops", "idx_chat_threads_user_updated"),
            ("ops", "idx_chat_audit_logs_thread_created"),
            ("knowledge", "idx_source_documents_updated"),
            ("knowledge", "idx_source_documents_attempt_status"),
            ("knowledge", "idx_rag_chunks_embedding_hnsw"),
            ("knowledge", "idx_rag_chunks_tsv_gin"),
            ("knowledge", "idx_rag_chunks_bigm_gin"),
        }.issubset(indexes)

    # show_bigm verification runs via knowledge_rw (search_path = knowledge, extensions)
    async with (
        await psycopg.AsyncConnection.connect(knowledge_test_db_dsn, prepare_threshold=None) as kn_conn,
        kn_conn.cursor() as kn_cur,
    ):
        await kn_cur.execute("SELECT show_bigm('연차 규정')")
        bigrams = (await kn_cur.fetchone())[0]
        assert "연차" in bigrams and "규정" in bigrams


@pytest.mark.asyncio
async def test_migration_runner_is_idempotent(
    migrated_test_db: str,
    migration_test_db_dsn: str,
) -> None:
    del migrated_test_db
    applied_again = await apply_migrations(migration_test_db_dsn)
    assert applied_again == []


@pytest.mark.asyncio
async def test_cross_schema_and_public_isolation_between_roles(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    mcp_readonly_test_dsn: str,
) -> None:
    del migrated_test_db
    # 1. ops_api_rw MUST NOT access knowledge.* tables (SQLSTATE 42501)
    async with await psycopg.AsyncConnection.connect(ops_test_db_dsn, prepare_threshold=None) as ops_conn:
        for stmt in (
            "SELECT 1 FROM knowledge.rag_chunks LIMIT 1",
            "SELECT 1 FROM knowledge.source_documents LIMIT 1",
        ):
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with ops_conn.cursor() as cur:
                    await cur.execute(stmt)
            assert exc_info.value.sqlstate == "42501"
            await ops_conn.rollback()

    # 2. knowledge_rw MUST NOT access ops.* tables (SQLSTATE 42501)
    async with await psycopg.AsyncConnection.connect(knowledge_test_db_dsn, prepare_threshold=None) as kn_conn:
        for table in (
            "ops.departments",
            "ops.employees",
            "ops.users",
            "ops.board_posts",
            "ops.policies",
            "ops.policy_revisions",
            "ops.domain_outbox",
            "ops.chat_threads",
            "ops.chat_audit_logs",
            "ops.checkpoints",
        ):
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with kn_conn.cursor() as cur:
                    await cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
            assert exc_info.value.sqlstate == "42501"
            await kn_conn.rollback()

    # 3. All 3 application roles MUST be denied ops.alembic_version AND CREATE in public schema (SQLSTATE 42501)
    for dsn in (ops_test_db_dsn, knowledge_test_db_dsn, mcp_readonly_test_dsn):
        async with await psycopg.AsyncConnection.connect(dsn, prepare_threshold=None) as conn:
            for denied_sql in (
                "SELECT version_num FROM ops.alembic_version LIMIT 1",
                "DELETE FROM ops.alembic_version",
                "CREATE TABLE public.should_not_be_allowed (id INT)",
            ):
                with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                    async with conn.cursor() as cur:
                        await cur.execute(denied_sql)
                assert exc_info.value.sqlstate == "42501"
                await conn.rollback()


@pytest.mark.asyncio
async def test_mcp_readonly_active_views_only_with_standalone_sql_fixture(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    mcp_readonly_test_dsn: str,
) -> None:
    del migrated_test_db
    dept_backend = new_uuidv7()
    dept_ga = new_uuidv7()
    dept_legacy = new_uuidv7()
    emp_active = new_uuidv7()
    emp_over_budget = new_uuidv7()
    emp_terminated = new_uuidv7()
    actor_id = new_uuidv7()
    post_active_id = new_uuidv7()
    post_legacy_dept_id = new_uuidv7()
    post_deleted_id = new_uuidv7()
    pol_active_id = new_uuidv7()
    pol_inactive_id = new_uuidv7()

    # Standalone SQL fixture (independent of scripts/seed_data.py)
    async with (
        await psycopg.AsyncConnection.connect(ops_test_db_dsn, autocommit=False, prepare_threshold=None) as rw_conn,
        rw_conn.transaction(),
        rw_conn.cursor() as cur,
    ):
        await cur.execute(
            """
            INSERT INTO ops.departments (id, dept_code, name, is_active)
            VALUES
                (%s, 'BACKEND', '백엔드팀', TRUE),
                (%s, 'GA', '총무팀', TRUE),
                (%s, 'LEGACY', '구사업부', FALSE)
            """,
            (dept_backend, dept_ga, dept_legacy),
        )
        await cur.execute(
            """
            INSERT INTO ops.employees (
                id, emp_code, name, department_id, role_title, employment_status,
                remaining_leave_days, monthly_expense_limit, monthly_expense_used
            )
            VALUES
                (%s, 'EMP-001', '김백엔드', %s, '시니어 엔지니어', 'ACTIVE', 12.5, 500000, 180000),
                (%s, 'EMP-OVER', '최초과', %s, '리드', 'ACTIVE', 5.0, 3000000000, 3100000000),
                (%s, 'EMP-TERM', '박퇴사', %s, '전 엔지니어', 'TERMINATED', 3.0, 500000, 100000)
            """,
            (emp_active, dept_backend, emp_over_budget, dept_legacy, emp_terminated, dept_backend),
        )
        await cur.execute(
            """
            INSERT INTO ops.users (id, user_key, display_name, employee_id, actor_role, status)
            VALUES (%s, 'ops-console', '운영 콘솔', NULL, 'OPERATOR', 'ACTIVE')
            """,
            (actor_id,),
        )
        await cur.execute(
            """
            INSERT INTO ops.board_posts (
                id, title, content, category, department_id, deleted_at,
                created_by_user_id, updated_by_user_id
            )
            VALUES
                (%s, '활성 공지', '공개 본문', 'NOTICE', %s, NULL, %s, %s),
                (%s, '구사업부 공지', '과거 부서 활성 본문', 'NOTICE', %s, NULL, %s, %s),
                (%s, '삭제 공지', '노출 금지', 'NOTICE', %s, NOW(), %s, %s)
            """,
            (
                post_active_id,
                dept_ga,
                actor_id,
                actor_id,
                post_legacy_dept_id,
                dept_legacy,
                actor_id,
                actor_id,
                post_deleted_id,
                dept_ga,
                actor_id,
                actor_id,
            ),
        )
        await cur.execute(
            """
            INSERT INTO ops.policies (
                id, doc_code, latest_version, current_version,
                created_by_user_id, updated_by_user_id
            )
            VALUES
                (%s, 'POL-EXPENSE', 2, 2, %s, %s),
                (%s, 'POL-RETIRED', 1, NULL, %s, %s)
            """,
            (pol_active_id, actor_id, actor_id, pol_inactive_id, actor_id, actor_id),
        )
        await cur.execute(
            """
            INSERT INTO ops.policy_revisions (
                id, policy_id, version, title, content_md, created_by_user_id
            )
            VALUES
                (%s, %s, 1, '사내 경비 규정 v1', '# v1', %s),
                (%s, %s, 2, '사내 경비 규정 v2', '# v2', %s),
                (%s, %s, 1, '폐지된 규정', '# retired', %s)
            """,
            (
                new_uuidv7(),
                pol_active_id,
                actor_id,
                new_uuidv7(),
                pol_active_id,
                actor_id,
                new_uuidv7(),
                pol_inactive_id,
                actor_id,
            ),
        )

    async with await psycopg.AsyncConnection.connect(mcp_readonly_test_dsn, prepare_threshold=None) as ro_conn:
        async with ro_conn.cursor() as cur:
            await cur.execute("SHOW search_path")
            assert (await cur.fetchone())[0] == "ops"
            await cur.execute("SHOW statement_timeout")
            assert (await cur.fetchone())[0] == "10s"
            await cur.execute("SHOW idle_in_transaction_session_timeout")
            assert (await cur.fetchone())[0] == "30s"

            # 1. Active VIEWs succeed, preserve inactive-department active records, exclude deleted/terminated
            await cur.execute("SELECT title, department FROM v_active_board_posts ORDER BY title")
            assert await cur.fetchall() == [("구사업부 공지", "구사업부"), ("활성 공지", "총무팀")]

            await cur.execute("SELECT doc_code, title, version FROM v_active_policies")
            assert await cur.fetchall() == [("POL-EXPENSE", "사내 경비 규정 v2", 2)]

            await cur.execute(
                """
                SELECT emp_code, department, remaining_leave_days, remaining_expense_budget
                FROM v_employee_ops_profile
                ORDER BY emp_code
                """
            )
            profiles = await cur.fetchall()
            assert len(profiles) == 2
            assert profiles[0][0] == "EMP-001"
            assert profiles[0][1] == "백엔드팀"
            assert float(profiles[0][2]) == 12.5
            assert profiles[0][3] == 320_000
            # Negative remaining_expense_budget and BIGINT (> 2^31) preserved, inactive dept still visible
            assert profiles[1][0] == "EMP-OVER"
            assert profiles[1][1] == "구사업부"
            assert profiles[1][3] == -100_000_000

        # 2. Direct SELECT on every base table in ops and knowledge fails with SQLSTATE 42501
        blocked_tables = [
            "ops.departments",
            "ops.employees",
            "ops.users",
            "ops.board_posts",
            "ops.policies",
            "ops.policy_revisions",
            "ops.domain_outbox",
            "ops.chat_threads",
            "ops.chat_audit_logs",
            "ops.alembic_version",
            "ops.checkpoints",
            "ops.checkpoint_blobs",
            "ops.checkpoint_writes",
            "knowledge.rag_chunks",
            "knowledge.source_documents",
        ]
        for table in blocked_tables:
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with ro_conn.cursor() as cur:
                    await cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
            assert exc_info.value.sqlstate == "42501"
            await ro_conn.rollback()

        # 3. DML mutations on base tables fail with 42501; JOIN views reject mutation structurally (55000)
        for stmt in (
            "UPDATE ops.employees SET remaining_leave_days = 99 WHERE emp_code = 'EMP-001'",
            "DELETE FROM ops.board_posts WHERE title = '활성 공지'",
        ):
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with ro_conn.cursor() as cur:
                    await cur.execute(stmt)
            assert exc_info.value.sqlstate == "42501"
            await ro_conn.rollback()

        for stmt in (
            "UPDATE ops.v_active_board_posts SET title = 'tampered'",
            "DELETE FROM ops.v_active_policies WHERE doc_code = 'POL-EXPENSE'",
        ):
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as view_exc:
                async with ro_conn.cursor() as cur:
                    await cur.execute(stmt)
            assert view_exc.value.sqlstate == "55000"
            await ro_conn.rollback()


@pytest.mark.asyncio
async def test_pgbouncer_compatible_pools_role_defaults_and_vector_registration(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
) -> None:
    del migrated_test_db
    ops_pool = create_ops_pool(ops_test_db_dsn)
    lg_pool = create_langgraph_pool(ops_test_db_dsn)
    kn_pool = create_knowledge_pool(knowledge_test_db_dsn)

    await ops_pool.open(wait=True)
    await lg_pool.open(wait=True)
    await kn_pool.open(wait=True)
    try:
        # check_db_health works safely for both tuple_row (ops/knowledge) and dict_row (langgraph)
        assert await check_db_health(ops_pool) is True
        assert await check_db_health(lg_pool) is True
        assert await check_db_health(kn_pool) is True

        async with ops_pool.connection() as conn:
            assert conn.prepare_threshold is None
            async with conn.cursor() as cur:
                await cur.execute("SHOW search_path")
                assert (await cur.fetchone())[0] == "ops"
                await cur.execute("SHOW statement_timeout")
                assert (await cur.fetchone())[0] == "15s"
                await cur.execute("SHOW idle_in_transaction_session_timeout")
                assert (await cur.fetchone())[0] == "30s"
                for i in range(6):
                    await cur.execute("SELECT %s::int", (i,))
                    assert (await cur.fetchone())[0] == i
                await cur.execute("SELECT count(*) FROM pg_prepared_statements")
                assert (await cur.fetchone())[0] == 0

        async with lg_pool.connection() as conn:
            assert conn.autocommit is True
            assert conn.prepare_threshold is None
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1 AS ok")
                assert await cur.fetchone() == {"ok": 1}
                for i in range(6):
                    await cur.execute("SELECT %s::int AS n", (i,))
                    assert await cur.fetchone() == {"n": i}
                await cur.execute("SELECT count(*) AS cnt FROM pg_prepared_statements")
                assert await cur.fetchone() == {"cnt": 0}

        async with kn_pool.connection() as conn:
            assert conn.prepare_threshold is None
            async with conn.cursor() as cur:
                await cur.execute("SHOW search_path")
                assert (await cur.fetchone())[0] == "knowledge, extensions"
                await cur.execute("SHOW statement_timeout")
                assert (await cur.fetchone())[0] == "15s"
                await cur.execute("SHOW idle_in_transaction_session_timeout")
                assert (await cur.fetchone())[0] == "30s"

                await cur.execute("SELECT %s::extensions.halfvec", (HalfVector([1.0, 2.0, 3.0]),))
                vec = (await cur.fetchone())[0]
                assert isinstance(vec, HalfVector)
                assert vec.to_list() == [1.0, 2.0, 3.0]
                for i in range(6):
                    await cur.execute("SELECT %s::int", (i,))
                    assert (await cur.fetchone())[0] == i
                await cur.execute("SELECT count(*) FROM pg_prepared_statements")
                assert (await cur.fetchone())[0] == 0
    finally:
        await ops_pool.close()
        await lg_pool.close()
        await kn_pool.close()


@pytest.mark.asyncio
async def test_ops_app_health_ready_and_metrics_with_real_db_pool(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    clean_redis_test_db: str,
) -> None:
    from app.ops.api.main import create_app

    del migrated_test_db
    settings = OpsSettings(
        app_env="local",
        ops_db_dsn=ops_test_db_dsn,
        redis_lock_url=clean_redis_test_db,
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    app = create_app(settings=settings, open_db_pool=True, open_redis=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health_resp = await client.get("/health")
            assert health_resp.status_code == 200
            assert health_resp.json() == {"status": "ok", "service": "api"}

            ready_resp = await client.get("/ready")
            assert ready_resp.status_code == 200
            assert ready_resp.json() == {"status": "ready", "ops_db": "ok", "draining": False}

            metrics_resp = await client.get("/metrics")
            assert metrics_resp.status_code == 200
            assert "api_active_sse_connections 0.0" in metrics_resp.text


@pytest.mark.asyncio
async def test_redis_thread_lock_lua_cas_against_live_redis(clean_redis_test_db: str) -> None:
    lock = RedisThreadLock(clean_redis_test_db, ttl_ms=5_000)
    try:
        lease_1 = await lock.try_acquire("live-redis-thread")
        assert lease_1 is not None
        assert await lock.is_locked("live-redis-thread") is True
        assert await lock.try_acquire("live-redis-thread") is None

        # Wrong token cannot release
        forged = LockLease(thread_id="live-redis-thread", owner_token="wrong-token", ttl_ms=5_000)
        assert await lock.release(forged) is False
        assert await lock.is_locked("live-redis-thread") is True

        # Owner token releases cleanly even after Redis SCRIPT FLUSH (EVALSHA -> NOSCRIPT reload)
        await lock._client.script_flush()
        assert await lock.release(lease_1) is True
        assert await lock.is_locked("live-redis-thread") is False

        # Re-acquire succeeds after release
        lease_2 = await lock.try_acquire("live-redis-thread")
        assert lease_2 is not None
        assert await lock.release(lease_2) is True
    finally:
        await lock.aclose()
