from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from alembic import context
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool

from ops_common.models.entities import BoardPost as _BoardPost  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import ChatAuditLog as _ChatAuditLog  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import ChatThread as _ChatThread  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import Department as _Department  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import Employee as _Employee  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import Policy as _Policy  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import PolicyRevision as _PolicyRevision  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.entities import User as _User  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.outbox import DomainOutbox as _DomainOutbox  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.outbox import OpsBase
from shared.db.sqlalchemy import to_sqlalchemy_psycopg_dsn

config = context.config
target_metadata = OpsBase.metadata

EXCLUDED_OPS_TABLES: frozenset[str] = frozenset(
    {
        "alembic_version",
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
        "checkpoint_migrations",
        "store",
        "store_migrations",
        "store_vectors",
        "vector_migrations",
        "v_active_board_posts",
        "v_active_policies",
        "v_employee_ops_profile",
    }
)
EXCLUDED_OPS_PREFIXES: tuple[str, ...] = ("checkpoint_", "store_", "v_")


def _is_excluded_ops_table(name: str | None) -> bool:
    if not name:
        return False
    return name in EXCLUDED_OPS_TABLES or name.startswith(EXCLUDED_OPS_PREFIXES)


def include_name(name: str | None, type_: str, parent_names: Mapping[Any, str | None]) -> bool:
    if type_ == "schema":
        return name == "ops"
    if type_ == "table":
        if parent_names.get("schema_name") != "ops":
            return False
        return not _is_excluded_ops_table(name)
    return True


def include_object(
    object_: Any,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    del compare_to
    if type_ == "table":
        if getattr(object_, "schema", None) != "ops":
            return False
        return not _is_excluded_ops_table(name)

    if reflected:
        table = getattr(object_, "table", None)
        if table is not None:
            if getattr(table, "schema", None) != "ops":
                return False
            if _is_excluded_ops_table(getattr(table, "name", None)):
                return False
    return True


def _resolve_dsn() -> str:
    attr_dsn = config.attributes.get("migration_dsn")
    if isinstance(attr_dsn, str) and attr_dsn.strip():
        return attr_dsn.strip()
    from db_migrations.runner import resolve_migration_dsn

    return resolve_migration_dsn()


def _on_version_apply(ctx: Any, step: Any, heads: Any, run_args: Any) -> None:
    del ctx, heads, run_args
    applied_revisions = config.attributes.get("applied_revisions")
    if isinstance(applied_revisions, list) and step.is_upgrade and not step.is_stamp:
        for rev_id in step.up_revision_ids:
            if rev_id:
                applied_revisions.append(rev_id)


def run_migrations_offline() -> None:
    url = to_sqlalchemy_psycopg_dsn(_resolve_dsn())
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table="alembic_version",
        version_table_schema="ops",
        include_schemas=True,
        include_name=include_name,
        include_object=include_object,
        compare_type=True,
        compare_server_default=True,
        on_version_apply=_on_version_apply,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = to_sqlalchemy_psycopg_dsn(_resolve_dsn())
    connectable = create_engine(
        url,
        poolclass=NullPool,
        connect_args={"prepare_threshold": None},
    )

    @event.listens_for(connectable, "connect")
    def _on_connect(dbapi_conn: Any, _connection_record: Any) -> None:
        with dbapi_conn.cursor() as cur:
            cur.execute("SET statement_timeout = 0")
            cur.execute("SET search_path TO ops, knowledge, extensions")
        # 이후 ROLLBACK이 발생해도 세션 단위 설정이 유지되도록 즉시 커밋한다.
        dbapi_conn.commit()

    @event.listens_for(connectable, "begin")
    def _on_begin(conn: Any) -> None:
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")

    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                version_table="alembic_version",
                version_table_schema="ops",
                include_schemas=True,
                include_name=include_name,
                include_object=include_object,
                compare_type=True,
                compare_server_default=True,
                transaction_per_migration=True,
                on_version_apply=_on_version_apply,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
