from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row

from shared.runtime.config import PG_DSN_SCHEMES, BaseServiceSettings, validate_production_dsn
from shared.runtime.logging import configure_logging

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent


def _resolve_alembic_ini_path() -> Path:
    if len(MIGRATIONS_DIR.parents) > 1:
        repo_candidate = MIGRATIONS_DIR.parents[1] / "alembic.ini"
        if repo_candidate.is_file():
            return repo_candidate
    cwd_candidate = Path.cwd() / "alembic.ini"
    if cwd_candidate.is_file():
        return cwd_candidate
    return Path("/app/alembic.ini")


ALEMBIC_INI_PATH = _resolve_alembic_ini_path()
ADVISORY_LOCK_KEY = "ai_agent_ops_flow:migrations"
BASELINE_REVISION = "0001_v0_1_0_initial"

POST_MIGRATION_GRANTS_SQL = """
GRANT USAGE ON SCHEMA ops TO ops_api_rw, mcp_readonly;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO ops_api_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO ops_api_rw;
GRANT USAGE ON SCHEMA knowledge, extensions TO knowledge_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA knowledge TO knowledge_rw;
REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM mcp_readonly;
GRANT SELECT ON ops.v_active_board_posts, ops.v_active_policies, ops.v_employee_ops_profile TO mcp_readonly;
REVOKE ALL ON TABLE ops.alembic_version FROM ops_api_rw, mcp_readonly, knowledge_rw, PUBLIC;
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
            allowed_schemes=PG_DSN_SCHEMES,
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
    async with await psycopg.AsyncConnection.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=None,
    ) as lg_conn:
        await lg_conn.execute("SET statement_timeout = 0")
        await lg_conn.execute("SET search_path TO ops")
        await AsyncPostgresSaver(lg_conn).setup()


def _run_alembic_sync(
    dsn: str,
    *,
    migrations_dir: Path,
) -> list[str]:
    # WHY: 테스트 conftest가 db_migrations.runner를 임포트할 때 alembic이 미리 로드되지 않도록 지연 임포트한다.
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI_PATH) if ALEMBIC_INI_PATH.exists() else None)
    cfg.set_main_option("script_location", str(migrations_dir))
    applied_revisions: list[str] = []
    cfg.attributes["migration_dsn"] = dsn
    cfg.attributes["applied_revisions"] = applied_revisions

    command.upgrade(cfg, "head")
    return applied_revisions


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
            applied_now = await asyncio.to_thread(
                _run_alembic_sync,
                dsn,
                migrations_dir=migrations_dir,
            )

            await _setup_langgraph_tables(dsn)

            async with conn.transaction(), conn.cursor() as cur:
                await cur.execute(POST_MIGRATION_GRANTS_SQL)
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
