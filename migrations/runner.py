from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg.rows import dict_row

from app.shared.config import BaseServiceSettings, validate_production_dsn
from app.shared.logging import configure_logging

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent
ALEMBIC_INI_PATH = MIGRATIONS_DIR.parent / "alembic.ini"
ADVISORY_LOCK_KEY = "ai_agent_ops_flow:migrations"
BASELINE_REVISION = "0001_v4_0_baseline"

POST_MIGRATION_GRANTS_SQL = """
GRANT USAGE ON SCHEMA ops TO ops_api_rw, mcp_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO ops_api_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO ops_api_rw;
GRANT USAGE ON SCHEMA knowledge, extensions TO knowledge_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA knowledge TO knowledge_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA knowledge TO knowledge_rw;
REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM mcp_readonly;
GRANT SELECT ON ops.v_active_board_posts, ops.v_active_policies, ops.v_employee_ops_profile TO mcp_readonly;
REVOKE ALL ON TABLE ops.alembic_version FROM ops_api_rw, mcp_readonly, knowledge_rw, PUBLIC;
"""

REVOKE_LEGACY_MIGRATIONS_SQL = """
REVOKE ALL ON TABLE ops.schema_migrations FROM ops_api_rw, mcp_readonly, knowledge_rw, PUBLIC;
"""


class _MigrationSettings(BaseServiceSettings):
    service_name: str = "migration"
    migration_db_dsn: str = "postgresql://postgres:postgres@postgres:5432/ops_flow"


def validate_migration_dsn(settings: _MigrationSettings, dsn: str) -> None:
    """운영 환경에서 기본·취약 마이그레이션 DB 비밀번호를 Fail-Closed로 차단한다."""
    settings.validate_common_startup()
    if settings.is_production:
        validate_production_dsn(
            "MIGRATION_DB_DSN",
            dsn,
            allowed_schemes=("postgresql", "postgres", "postgresql+psycopg"),
        )


def resolve_migration_dsn(cli_dsn: str | None = None) -> str:
    """CLI 인자, 환경변수, `.env` 순으로 MIGRATION_DB_DSN을 결정한다."""
    if cli_dsn and cli_dsn.strip():
        return cli_dsn.strip()
    env_dsn = os.environ.get("MIGRATION_DB_DSN", "").strip()
    if env_dsn:
        return env_dsn
    return _MigrationSettings().migration_db_dsn


async def _setup_langgraph_tables(dsn: str) -> None:
    """전용 `autocommit=True` 커넥션에서 LangGraph Saver·Store 테이블을 멱등 초기화한다."""
    async with await psycopg.AsyncConnection.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=None,
    ) as lg_conn:
        await lg_conn.execute("SET statement_timeout = 0")
        await lg_conn.execute("SET search_path TO ops")
        await AsyncPostgresSaver(lg_conn).setup()
        await AsyncPostgresStore(lg_conn).setup()


def _run_alembic_sync(
    dsn: str,
    *,
    migrations_dir: Path,
    should_stamp_baseline: bool,
) -> list[str]:
    """Alembic stamp·upgrade를 동기 실행한다(`asyncio.to_thread`에서 호출).

    테스트 conftest가 `migrations.runner`를 임포트할 때 `sys.modules`에 `alembic`이
    미리 올라가지 않도록 여기서 지연 임포트한다.
    """
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI_PATH) if ALEMBIC_INI_PATH.exists() else None)
    cfg.set_main_option("script_location", str(migrations_dir))
    applied_revisions: list[str] = []
    cfg.attributes["migration_dsn"] = dsn
    cfg.attributes["applied_revisions"] = applied_revisions

    if should_stamp_baseline:
        logger.info(
            "ops.alembic_version 없이 기존 ops.schema_migrations를 감지해 %s 리비전으로 스탬프함",
            BASELINE_REVISION,
            extra={"event": "migration_legacy_stamp", "revision": BASELINE_REVISION},
        )
        command.stamp(cfg, BASELINE_REVISION)

    command.upgrade(cfg, "head")
    return applied_revisions


async def _detect_migration_state(conn: psycopg.AsyncConnection) -> tuple[bool, bool]:
    """`(should_stamp_baseline, has_legacy_schema_migrations)` 상태를 판별한다."""
    async with conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            """
            SELECT to_regclass('ops.alembic_version') IS NOT NULL AS has_alembic,
                   to_regclass('ops.schema_migrations') IS NOT NULL AS has_legacy
            """
        )
        row = await cur.fetchone()
        has_alembic = bool(row[0]) if row else False
        has_legacy = bool(row[1]) if row else False

        alembic_has_rows = False
        if has_alembic:
            await cur.execute("SELECT 1 FROM ops.alembic_version LIMIT 1")
            alembic_has_rows = (await cur.fetchone()) is not None

        legacy_has_init = False
        if has_legacy:
            await cur.execute(
                "SELECT 1 FROM ops.schema_migrations WHERE version = %s LIMIT 1",
                ("001_init.sql",),
            )
            legacy_has_init = (await cur.fetchone()) is not None

    should_stamp_baseline = legacy_has_init and not alembic_has_rows
    return should_stamp_baseline, has_legacy


async def apply_migrations(dsn: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """마이그레이션 단일 진입점. Alembic upgrade, LangGraph 테이블 초기화, 3개 역할 GRANT·REVOKE를 순서대로 실행한다."""
    applied_now: list[str] = []

    async with await psycopg.AsyncConnection.connect(
        dsn,
        autocommit=False,
        prepare_threshold=None,
    ) as conn:
        async with conn.transaction(), conn.cursor() as cur:
            await cur.execute("SET statement_timeout = 0")
            await cur.execute("SET search_path TO ops, knowledge, extensions")
            await cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (ADVISORY_LOCK_KEY,))

        try:
            should_stamp_baseline, has_legacy = await _detect_migration_state(conn)

            applied_now = await asyncio.to_thread(
                _run_alembic_sync,
                dsn,
                migrations_dir=migrations_dir,
                should_stamp_baseline=should_stamp_baseline,
            )

            await _setup_langgraph_tables(dsn)

            async with conn.transaction(), conn.cursor() as cur:
                await cur.execute(POST_MIGRATION_GRANTS_SQL)
                if has_legacy:
                    await cur.execute(REVOKE_LEGACY_MIGRATIONS_SQL)
        finally:
            if not conn.closed:
                with suppress(Exception):
                    await conn.rollback()
                with suppress(Exception):
                    async with conn.transaction(), conn.cursor() as cur:
                        await cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (ADVISORY_LOCK_KEY,))

    return applied_now


def main() -> None:
    settings = _MigrationSettings()
    configure_logging(
        settings.service_name,
        settings.log_level,
        log_format=settings.log_format,
        app_env=settings.app_env,
    )

    parser = argparse.ArgumentParser(description="Apply Alembic & LangGraph migrations for ai-agent-ops-flow.")
    parser.add_argument(
        "--dsn",
        default=None,
        help="Direct PostgreSQL DSN override (defaults to MIGRATION_DB_DSN from environment/.env).",
    )
    args = parser.parse_args()

    dsn = resolve_migration_dsn(args.dsn)
    validate_migration_dsn(settings, dsn)
    applied = asyncio.run(apply_migrations(dsn))
    if applied:
        logger.info(
            "마이그레이션 리비전 %d건 적용 완료: %s",
            len(applied),
            ", ".join(applied),
            extra={"event": "migration_applied", "applied_revisions": applied},
        )
    else:
        logger.info(
            "DB 스키마가 이미 최신 상태임 (LangGraph 테이블·3개 역할 권한 검증 완료)",
            extra={"event": "migration_up_to_date", "applied_revisions": []},
        )


if __name__ == "__main__":
    main()
