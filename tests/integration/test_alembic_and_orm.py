from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import errors
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Integer,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from app.knowledge.models import KnowledgeBase
from app.shared.sqlalchemy import (
    check_engine_health,
    create_async_pg_engine,
    probe_engine_startup,
)
from migrations.runner import BASELINE_REVISION, apply_migrations

REPO_ROOT = Path(__file__).resolve().parents[2]


def _replace_db_name(dsn: str, db_name: str, *, user: str | None = None, password: str | None = None) -> str:
    parsed = urlparse(dsn)
    u = user or parsed.username or "postgres"
    pw = password or parsed.password or "postgres"
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    return urlunparse(("postgresql", f"{u}:{pw}@{host}:{port}", f"/{db_name}", "", "", ""))


async def _create_ephemeral_db(migration_dsn: str, db_name: str) -> str:
    admin_dsn = _replace_db_name(migration_dsn, "postgres")
    async with await psycopg.AsyncConnection.connect(admin_dsn, autocommit=True, prepare_threshold=None) as conn:
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{db_name}"')

    target_dsn = _replace_db_name(migration_dsn, db_name)
    async with await psycopg.AsyncConnection.connect(target_dsn, autocommit=True, prepare_threshold=None) as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS ops")
        await conn.execute("CREATE SCHEMA IF NOT EXISTS knowledge")
        await conn.execute("CREATE SCHEMA IF NOT EXISTS extensions")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector SCHEMA extensions")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_bigm SCHEMA extensions")
        await conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    return target_dsn


async def _drop_ephemeral_db(migration_dsn: str, db_name: str) -> None:
    admin_dsn = _replace_db_name(migration_dsn, "postgres")
    async with await psycopg.AsyncConnection.connect(admin_dsn, autocommit=True, prepare_threshold=None) as conn:
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')


def _expected_pg_udt(col_type: object) -> str:
    from pgvector.sqlalchemy import Vector

    if isinstance(col_type, BigInteger):
        return "int8"
    if isinstance(col_type, SmallInteger):
        return "int2"
    if isinstance(col_type, Integer):
        return "int4"
    if isinstance(col_type, Text):
        return "text"
    if isinstance(col_type, String):
        return "varchar"
    if isinstance(col_type, Boolean):
        return "bool"
    if isinstance(col_type, DateTime):
        return "timestamptz"
    if isinstance(col_type, PG_UUID):
        return "uuid"
    if isinstance(col_type, JSONB):
        return "jsonb"
    if isinstance(col_type, TSVECTOR):
        return "tsvector"
    if isinstance(col_type, Vector):
        return "vector"
    raise AssertionError(f"Unsupported SQLAlchemy type in parity check: {col_type!r}")


@pytest.mark.asyncio
async def test_fresh_db_alembic_apply_idempotent_and_zero_diff_check(
    migration_test_db_dsn: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    mcp_readonly_test_dsn: str,
) -> None:
    db_name = "ops_flow_alembic_fresh_test"
    target_dsn = await _create_ephemeral_db(migration_test_db_dsn, db_name)
    try:
        applied_first = await apply_migrations(target_dsn)
        assert applied_first == [BASELINE_REVISION]

        applied_second = await apply_migrations(target_dsn)
        assert applied_second == []

        # Run `alembic check` CLI against the freshly migrated DB (including LangGraph, knowledge, VIEWs)
        env = dict(os.environ)
        env["MIGRATION_DB_DSN"] = target_dsn
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "check"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"alembic check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "No new upgrade operations detected" in proc.stdout

        # Verify all 3 runtime roles are denied access to ops.alembic_version (SQLSTATE 42501)
        ops_pw = urlparse(ops_test_db_dsn).password or "ops_rw_pass"
        kn_pw = urlparse(knowledge_test_db_dsn).password or "knowledge_rw_pass"
        mcp_pw = urlparse(mcp_readonly_test_dsn).password or "mcp_ro_pass"
        role_dsns = [
            _replace_db_name(target_dsn, db_name, user="ops_api_rw", password=ops_pw),
            _replace_db_name(target_dsn, db_name, user="knowledge_rw", password=kn_pw),
            _replace_db_name(target_dsn, db_name, user="mcp_readonly", password=mcp_pw),
        ]
        for role_dsn in role_dsns:
            async with await psycopg.AsyncConnection.connect(role_dsn, prepare_threshold=None) as conn:
                with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                    async with conn.cursor() as cur:
                        await cur.execute("SELECT version_num FROM ops.alembic_version LIMIT 1")
                assert exc_info.value.sqlstate == "42501"
                await conn.rollback()
    finally:
        await _drop_ephemeral_db(migration_test_db_dsn, db_name)


@pytest.mark.asyncio
async def test_legacy_v4_0_db_seamless_stamp_and_3role_revoke_on_both_version_tables(
    migration_test_db_dsn: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
    mcp_readonly_test_dsn: str,
) -> None:
    import importlib

    baseline_mod = importlib.import_module("migrations.versions.0001_v4_0_baseline")
    db_name = "ops_flow_alembic_legacy_test"
    target_dsn = await _create_ephemeral_db(migration_test_db_dsn, db_name)
    try:
        # Simulate pre-v4.1 database: v4.0 baseline DDL + ops.schema_migrations('001_init.sql'), NO ops.alembic_version
        async with await psycopg.AsyncConnection.connect(
            target_dsn, autocommit=False, prepare_threshold=None
        ) as conn:
            async with conn.transaction(), conn.cursor() as cur:
                await cur.execute("SET search_path TO ops, knowledge, extensions")
                await cur.execute(
                    """
                    CREATE TABLE ops.schema_migrations (
                        version VARCHAR(64) PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                for stmt in baseline_mod._BASELINE_DDL_STATEMENTS:
                    await cur.execute(stmt)
                await cur.execute("INSERT INTO ops.schema_migrations (version) VALUES ('001_init.sql')")
                # Simulate v4.0 leaked privilege on schema_migrations before v4.1 runner fixes it
                await cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO ops_api_rw")

        # Must stamp 0001_v4_0_baseline and reach head with zero DuplicateTable errors
        applied = await apply_migrations(target_dsn)
        assert applied == []

        # Verify both ops.alembic_version (stamped) and ops.schema_migrations (preserved) exist
        async with await psycopg.AsyncConnection.connect(target_dsn, prepare_threshold=None) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT version_num FROM ops.alembic_version")
                assert await cur.fetchall() == [(BASELINE_REVISION,)]
                await cur.execute("SELECT version FROM ops.schema_migrations")
                assert await cur.fetchall() == [("001_init.sql",)]

        # Verify all 3 runtime roles are denied BOTH ops.alembic_version AND ops.schema_migrations (SQLSTATE 42501)
        ops_pw = urlparse(ops_test_db_dsn).password or "ops_rw_pass"
        kn_pw = urlparse(knowledge_test_db_dsn).password or "knowledge_rw_pass"
        mcp_pw = urlparse(mcp_readonly_test_dsn).password or "mcp_ro_pass"
        role_dsns = [
            _replace_db_name(target_dsn, db_name, user="ops_api_rw", password=ops_pw),
            _replace_db_name(target_dsn, db_name, user="knowledge_rw", password=kn_pw),
            _replace_db_name(target_dsn, db_name, user="mcp_readonly", password=mcp_pw),
        ]
        for role_dsn in role_dsns:
            async with await psycopg.AsyncConnection.connect(role_dsn, prepare_threshold=None) as conn:
                for table in ("ops.alembic_version", "ops.schema_migrations"):
                    with pytest.raises(errors.InsufficientPrivilege) as exc_info:
                        async with conn.cursor() as cur:
                            await cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
                    assert exc_info.value.sqlstate == "42501"
                    await conn.rollback()

        # Confirm `alembic check` is also exit 0 on the legacy-upgraded DB (ignores preserved ops.schema_migrations)
        env = dict(os.environ)
        env["MIGRATION_DB_DSN"] = target_dsn
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "check"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"alembic check failed on legacy DB:\n{proc.stdout}\n{proc.stderr}"
    finally:
        await _drop_ephemeral_db(migration_test_db_dsn, db_name)


@pytest.mark.asyncio
async def test_three_app_sqlalchemy_engines_zero_prepared_statements_and_health(
    migrated_test_db: str,
    ops_test_db_dsn: str,
    knowledge_test_db_dsn: str,
) -> None:
    del migrated_test_db
    engines = [
        ("api", create_async_pg_engine(ops_test_db_dsn, pool_size=4, max_overflow=2)),
        ("outbox-relay", create_async_pg_engine(ops_test_db_dsn, pool_size=1, max_overflow=1)),
        ("rag-worker", create_async_pg_engine(knowledge_test_db_dsn, pool_size=2, max_overflow=2)),
    ]
    try:
        for name, engine in engines:
            await probe_engine_startup(engine, timeout_sec=5.0)
            healthy, err = await check_engine_health(engine, timeout_sec=3.0)
            assert healthy is True, f"{name} engine failed health check: {err}"
            assert err is None

            async with engine.connect() as conn:
                for i in range(6):
                    res = await conn.execute(text("SELECT :n AS val"), {"n": i})
                    assert res.scalar() == i
                prep_count = (await conn.execute(text("SELECT count(*) FROM pg_prepared_statements"))).scalar()
                assert prep_count == 0, f"{name} engine created PostgreSQL prepared statements: {prep_count}"
    finally:
        for _name, engine in engines:
            await engine.dispose()


@pytest.mark.asyncio
async def test_knowledge_base_orm_matches_information_schema_columns(
    migrated_test_db: str,
    migration_test_db_dsn: str,
) -> None:
    """Guard against schema drift for Alembic-excluded `KnowledgeBase` tables."""
    del migrated_test_db
    async with (
        await psycopg.AsyncConnection.connect(migration_test_db_dsn, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        for table in KnowledgeBase.metadata.tables.values():
            await cur.execute(
                """
                SELECT column_name, udt_name, is_nullable, character_maximum_length
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                ORDER BY ordinal_position
                """,
                (table.schema, table.name),
            )
            db_cols = {
                row[0]: {"udt_name": row[1], "is_nullable": row[2] == "YES", "char_len": row[3]}
                for row in await cur.fetchall()
            }
            orm_cols = {col.name: col for col in table.columns}
            assert set(orm_cols.keys()) == set(db_cols.keys()), (
                f"Column mismatch for {table.schema}.{table.name}: "
                f"ORM={sorted(orm_cols.keys())} vs DB={sorted(db_cols.keys())}"
            )
            for col_name, col in orm_cols.items():
                db_info = db_cols[col_name]
                assert _expected_pg_udt(col.type) == db_info["udt_name"], (
                    f"Type mismatch for {table.name}.{col_name}: "
                    f"ORM={col.type!r} vs DB={db_info['udt_name']}"
                )
                assert bool(col.nullable) == db_info["is_nullable"], (
                    f"Nullable mismatch for {table.name}.{col_name}: "
                    f"ORM={col.nullable} vs DB={db_info['is_nullable']}"
                )
                if isinstance(col.type, String) and col.type.length is not None:
                    assert col.type.length == db_info["char_len"]


@pytest.mark.asyncio
async def test_alembic_begin_hook_enforces_5s_lock_timeout_and_releases_advisory_lock(
    migration_test_db_dsn: str,
) -> None:
    """Verify migrations/env.py `begin` hook sets `lock_timeout='5s'`, fails fast (55P03) under ACCESS EXCLUSIVE lock, and unlocks advisory lock."""
    import shutil
    import tempfile
    import time

    from sqlalchemy.exc import OperationalError

    db_name = "ops_flow_alembic_lock_timeout_test"
    target_dsn = await _create_ephemeral_db(migration_test_db_dsn, db_name)
    try:
        applied_first = await apply_migrations(target_dsn)
        assert applied_first == [BASELINE_REVISION]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_migrations = Path(tmpdir) / "migrations"
            shutil.copytree(REPO_ROOT / "migrations", tmp_migrations)
            probe_rev = tmp_migrations / "versions" / "0002_lock_timeout_probe.py"
            probe_rev.write_text(
                (
                    "from alembic import op\n"
                    "import sqlalchemy as sa\n\n"
                    "revision = '0002_lock_timeout_probe'\n"
                    "down_revision = '0001_v4_0_baseline'\n"
                    "branch_labels = None\n"
                    "depends_on = None\n\n"
                    "def upgrade() -> None:\n"
                    "    conn = op.get_bind()\n"
                    "    assert conn.execute(sa.text('SHOW lock_timeout')).scalar() == '5s'\n"
                    "    assert conn.execute(sa.text('SHOW statement_timeout')).scalar() == '0'\n"
                    "    op.execute('ALTER TABLE ops.board_posts ADD COLUMN _lock_probe INT')\n\n"
                    "def downgrade() -> None:\n"
                    "    pass\n"
                ),
                encoding="utf-8",
            )

            async with await psycopg.AsyncConnection.connect(
                target_dsn, autocommit=False, prepare_threshold=None
            ) as blocker:
                await blocker.execute("LOCK TABLE ops.board_posts IN ACCESS EXCLUSIVE MODE")
                started = time.monotonic()
                with pytest.raises(OperationalError) as exc_info:
                    await apply_migrations(target_dsn, migrations_dir=tmp_migrations)
                elapsed = time.monotonic() - started
                assert getattr(exc_info.value.orig, "sqlstate", None) == "55P03"
                assert 4.5 <= elapsed <= 9.0, f"Expected ~5s lock_timeout fail-fast, got {elapsed:.2f}s"
                await blocker.rollback()

        # Verify migrations/runner.py finally block cleanly released the session advisory lock
        async with await psycopg.AsyncConnection.connect(
            target_dsn, autocommit=True, prepare_threshold=None
        ) as verify_conn:
            async with verify_conn.cursor() as cur:
                await cur.execute("SELECT pg_try_advisory_lock(hashtext('ai_agent_ops_flow:migrations'))")
                acquired = (await cur.fetchone())[0]
                assert acquired is True, "Advisory lock remained held after Alembic lock_timeout failure"
                await cur.execute("SELECT pg_advisory_unlock(hashtext('ai_agent_ops_flow:migrations'))")
    finally:
        await _drop_ephemeral_db(migration_test_db_dsn, db_name)
