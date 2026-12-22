from __future__ import annotations

import httpx
import psycopg
import pytest
from pgvector import Vector
from psycopg import errors

from app.ops.config import OpsSettings
from app.ops.locks import LockLease, RedisThreadLock
from app.ops.main import create_app
from app.shared.database import (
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
        assert (await su_cur.fetchone())[0] == "100"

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

        # Verify ops schema tables (domain + migration + LangGraph Saver/Store)
        await su_cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'ops' AND table_type = 'BASE TABLE'
            """
        )
        ops_tables = {row[0] for row in await su_cur.fetchall()}
        assert {
            "employees",
            "board_posts",
            "policy_docs",
            "domain_outbox",
            "chat_audit_logs",
            "alembic_version",
            "checkpoints",
            "checkpoint_blobs",
            "checkpoint_writes",
            "store",
        }.issubset(ops_tables)

        # Verify knowledge schema tables
        await su_cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'knowledge' AND table_type = 'BASE TABLE'
            """
        )
        knowledge_tables = {row[0] for row in await su_cur.fetchall()}
        assert {"source_sync_state", "rag_chunks"}.issubset(knowledge_tables)

        # Verify partial indexes across both schemas
        await su_cur.execute(
            """
            SELECT schemaname, indexname
            FROM pg_indexes
            WHERE schemaname IN ('ops', 'knowledge')
            """
        )
        indexes = {(row[0], row[1]) for row in await su_cur.fetchall()}
        assert {
            ("ops", "uq_policy_docs_active"),
            ("ops", "idx_domain_outbox_pending"),
            ("ops", "idx_chat_audit_logs_thread_created"),
            ("knowledge", "idx_source_sync_state_updated"),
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
            "SELECT 1 FROM knowledge.source_sync_state LIMIT 1",
        ):
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with ops_conn.cursor() as cur:
                    await cur.execute(stmt)
            assert exc_info.value.sqlstate == "42501"
            await ops_conn.rollback()

    # 2. knowledge_rw MUST NOT access ops.* tables (SQLSTATE 42501)
    async with await psycopg.AsyncConnection.connect(knowledge_test_db_dsn, prepare_threshold=None) as kn_conn:
        for table in (
            "ops.employees",
            "ops.board_posts",
            "ops.policy_docs",
            "ops.domain_outbox",
            "ops.chat_audit_logs",
            "ops.checkpoints",
            "ops.store",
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
    # Standalone SQL fixture (independent of scripts/seed_data.py)
    async with (
        await psycopg.AsyncConnection.connect(ops_test_db_dsn, autocommit=False, prepare_threshold=None) as rw_conn,
        rw_conn.transaction(),
        rw_conn.cursor() as cur,
    ):
        await cur.execute(
            """
            INSERT INTO ops.employees (
                emp_code, name, department, role_title,
                remaining_leave_days, monthly_expense_limit, monthly_expense_used
            )
            VALUES ('EMP-001', '김백엔드', '백엔드팀', '시니어 엔지니어', 12.5, 500000, 180000)
            """
        )
        await cur.execute(
            """
            INSERT INTO ops.board_posts (seed_key, title, content, category, department, is_deleted)
            VALUES
                ('active_post', '활성 공지', '공개 본문', 'NOTICE', '총무팀', FALSE),
                ('deleted_post', '삭제 공지', '노출 금지', 'NOTICE', '총무팀', TRUE)
            """
        )
        await cur.execute(
            """
            INSERT INTO ops.policy_docs (doc_code, title, version, content_md, is_active)
            VALUES
                ('POL-EXPENSE', '사내 경비 규정 v2', 2, '# v2', TRUE),
                ('POL-EXPENSE', '사내 경비 규정 v1', 1, '# v1', FALSE)
            """
        )

    async with await psycopg.AsyncConnection.connect(mcp_readonly_test_dsn, prepare_threshold=None) as ro_conn:
        async with ro_conn.cursor() as cur:
            await cur.execute("SHOW search_path")
            assert (await cur.fetchone())[0] == "ops"
            await cur.execute("SHOW statement_timeout")
            assert (await cur.fetchone())[0] == "10s"
            await cur.execute("SHOW idle_in_transaction_session_timeout")
            assert (await cur.fetchone())[0] == "30s"

            # 1. Active VIEWs succeed and exclude deleted/inactive records
            await cur.execute("SELECT title FROM v_active_board_posts")
            assert await cur.fetchall() == [("활성 공지",)]

            await cur.execute("SELECT doc_code, version FROM v_active_policies")
            assert await cur.fetchall() == [("POL-EXPENSE", 2)]

            await cur.execute(
                """
                SELECT emp_code, department, remaining_leave_days, remaining_expense_budget
                FROM v_employee_ops_profile
                WHERE emp_code = 'EMP-001'
                """
            )
            profile = await cur.fetchone()
            assert profile is not None
            assert profile[0] == "EMP-001"
            assert profile[1] == "백엔드팀"
            assert float(profile[2]) == 12.5
            assert profile[3] == 320000

        # 2. Direct SELECT on every base table in ops and knowledge fails with SQLSTATE 42501
        blocked_tables = [
            "ops.employees",
            "ops.board_posts",
            "ops.policy_docs",
            "ops.domain_outbox",
            "ops.chat_audit_logs",
            "ops.alembic_version",
            "ops.checkpoints",
            "ops.checkpoint_blobs",
            "ops.checkpoint_writes",
            "ops.store",
            "knowledge.rag_chunks",
            "knowledge.source_sync_state",
        ]
        for table in blocked_tables:
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with ro_conn.cursor() as cur:
                    await cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
            assert exc_info.value.sqlstate == "42501"
            await ro_conn.rollback()

        # 3. DML mutations on base tables and active VIEWs fail with SQLSTATE 42501
        for stmt in (
            "UPDATE ops.employees SET remaining_leave_days = 99 WHERE emp_code = 'EMP-001'",
            "DELETE FROM ops.board_posts WHERE seed_key = 'active_post'",
            "UPDATE ops.v_active_board_posts SET title = 'tampered'",
            "DELETE FROM ops.v_active_policies WHERE doc_code = 'POL-EXPENSE'",
        ):
            with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                async with ro_conn.cursor() as cur:
                    await cur.execute(stmt)
            assert exc_info.value.sqlstate == "42501"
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

                await cur.execute("SELECT %s::vector", (Vector([1.0, 2.0, 3.0]),))
                vec = (await cur.fetchone())[0]
                assert isinstance(vec, Vector)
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
        assert await lock.renew(lease_1) is True

        # Wrong token cannot renew or release
        forged = LockLease(thread_id="live-redis-thread", owner_token="wrong-token", ttl_ms=5_000)
        assert await lock.renew(forged) is False
        assert await lock.release(forged) is False
        assert await lock.is_locked("live-redis-thread") is True

        # Owner token renews and releases cleanly even after Redis SCRIPT FLUSH (EVALSHA -> NOSCRIPT reload)
        await lock._client.script_flush()
        assert await lock.renew(lease_1) is True
        await lock._client.script_flush()
        assert await lock.release(lease_1) is True
        assert await lock.is_locked("live-redis-thread") is False

        # Re-acquire succeeds after release
        lease_2 = await lock.try_acquire("live-redis-thread")
        assert lease_2 is not None
        assert await lock.release(lease_2) is True
    finally:
        await lock.aclose()
