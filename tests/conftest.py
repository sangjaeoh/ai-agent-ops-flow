from __future__ import annotations

import os
import re
import time
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import httpx
import psycopg
import pytest
import pytest_asyncio
from redis import asyncio as redis_asyncio

_TRUNCATE_TABLES_SQL = """
TRUNCATE TABLE
    ops.departments,
    ops.employees,
    ops.users,
    ops.board_posts,
    ops.policies,
    ops.policy_revisions,
    ops.domain_outbox,
    ops.chat_threads,
    ops.chat_audit_logs,
    ops.checkpoints,
    ops.checkpoint_blobs,
    ops.checkpoint_writes,
    knowledge.source_documents,
    knowledge.rag_chunks
RESTART IDENTITY CASCADE
"""


_QUOTED_ENV_RE = re.compile(r"""^(['"])(.*?)\1(?:\s+#.*)?$""")

_DOTENV_INFRA_KEYS: frozenset[str] = frozenset(
    {
        "POSTGRES_HOST_PORT",
        "REDIS_HOST_PORT",
        "RABBITMQ_HOST_PORT",
        "RABBITMQ_MGMT_HOST_PORT",
        "RABBITMQ_MGMT_PORT",
        "LITELLM_HOST_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "OPS_API_RW_PASSWORD",
        "KNOWLEDGE_RW_PASSWORD",
        "MCP_RO_PASSWORD",
        "RABBITMQ_DEFAULT_USER",
        "RABBITMQ_DEFAULT_PASS",
        "INTERNAL_API_TOKEN",
        "MCP_API_TOKEN",
        "LITELLM_MASTER_KEY",
        "MIGRATION_TEST_DB_DSN",
        "OPS_TEST_DB_DSN",
        "KNOWLEDGE_TEST_DB_DSN",
        "MCP_READONLY_TEST_DB_DSN",
        "REDIS_TEST_URL",
        "RABBITMQ_TEST_URL",
    }
)


def _parse_dotenv_value(raw_val: str) -> str:
    val = raw_val.strip()
    if not val:
        return ""
    quoted = _QUOTED_ENV_RE.match(val)
    if quoted:
        return quoted.group(2)
    return re.split(r"\s+#", val, maxsplit=1)[0].strip()


def _load_dotenv_defaults() -> None:
    """루트 `.env`에서 인프라/테스트 연결 키 기본값만 로드하고 이미 설정된 `os.environ` 키는 덮어쓰지 않는다."""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not key or key not in _DOTENV_INFRA_KEYS or key in os.environ:
            continue
        os.environ.setdefault(key, _parse_dotenv_value(raw_val))


_load_dotenv_defaults()


def _default_pg_port() -> int:
    raw = os.environ.get("POSTGRES_HOST_PORT", "5432").strip()
    return int(raw) if raw.isdigit() else 5432


def _default_redis_port() -> int:
    raw = os.environ.get("REDIS_HOST_PORT", "6379").strip()
    return int(raw) if raw.isdigit() else 6379


def _default_rabbitmq_port() -> int:
    raw = os.environ.get("RABBITMQ_HOST_PORT", "5672").strip()
    return int(raw) if raw.isdigit() else 5672


def _default_rabbitmq_mgmt_port() -> int:
    raw = (os.environ.get("RABBITMQ_MGMT_HOST_PORT") or os.environ.get("RABBITMQ_MGMT_PORT") or "15672").strip()
    return int(raw) if raw.isdigit() else 15672


def _build_pg_dsn(user: str, password: str, *, db_name: str = "ops_flow_test") -> str:
    return urlunparse(("postgresql", f"{user}:{password}@localhost:{_default_pg_port()}", f"/{db_name}", "", "", ""))


def _derive_role_dsn(base_dsn: str, user: str, password: str) -> str:
    parsed = urlparse(base_dsn)
    host = parsed.hostname or "localhost"
    port = parsed.port or _default_pg_port()
    db_name = parsed.path.lstrip("/") or "ops_flow_test"
    return urlunparse(("postgresql", f"{user}:{password}@{host}:{port}", f"/{db_name}", "", "", ""))


def _resolve_migration_test_db_dsn() -> str:
    explicit = os.environ.get("MIGRATION_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    pg_user = os.environ.get("POSTGRES_USER", "postgres")
    pg_password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    return _build_pg_dsn(pg_user, pg_password)


def _resolve_ops_test_db_dsn(migration_dsn: str) -> str:
    explicit = os.environ.get("OPS_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    password = os.environ.get("OPS_API_RW_PASSWORD", "ops_rw_pass")
    return _derive_role_dsn(migration_dsn, "ops_api_rw", password)


def _resolve_knowledge_test_db_dsn(migration_dsn: str) -> str:
    explicit = os.environ.get("KNOWLEDGE_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    password = os.environ.get("KNOWLEDGE_RW_PASSWORD", "knowledge_rw_pass")
    return _derive_role_dsn(migration_dsn, "knowledge_rw", password)


def _resolve_mcp_readonly_test_db_dsn(migration_dsn: str) -> str:
    explicit = os.environ.get("MCP_READONLY_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    password = os.environ.get("MCP_RO_PASSWORD", "mcp_ro_pass")
    return _derive_role_dsn(migration_dsn, "mcp_readonly", password)


def _resolve_redis_test_url() -> str:
    explicit = os.environ.get("REDIS_TEST_URL", "").strip()
    if explicit:
        return explicit
    return f"redis://localhost:{_default_redis_port()}/2"


def _resolve_rabbitmq_test_url() -> str:
    explicit = os.environ.get("RABBITMQ_TEST_URL", "").strip()
    if explicit:
        return explicit
    user = os.environ.get("RABBITMQ_DEFAULT_USER", "ops_flow")
    password = os.environ.get("RABBITMQ_DEFAULT_PASS", "ops_flow_pass")
    return f"amqp://{user}:{password}@localhost:{_default_rabbitmq_port()}/ops_flow_test"


_RABBITMQ_MGMT_TRANSIENT_STATUSES: frozenset[int] = frozenset({500, 502, 503, 504})
_RABBITMQ_MGMT_MAX_ATTEMPTS = 8
_RABBITMQ_MGMT_DEADLINE_SEC = 20.0


def _ensure_rabbitmq_test_vhost(amqp_url: str) -> None:
    """Idempotently create the isolated RabbitMQ test vhost via Management HTTP API (15672)."""
    parsed = urlparse(amqp_url)
    host = parsed.hostname or "localhost"
    user = parsed.username or os.environ.get("RABBITMQ_DEFAULT_USER", "ops_flow")
    password = parsed.password or os.environ.get("RABBITMQ_DEFAULT_PASS", "ops_flow_pass")
    vhost = parsed.path.lstrip("/") or "ops_flow_test"
    mgmt_port = _default_rabbitmq_mgmt_port()
    mgmt_base = f"http://{host}:{mgmt_port}/api"
    vhost_quoted = quote(vhost, safe="")
    user_quoted = quote(user, safe="")

    deadline = time.monotonic() + _RABBITMQ_MGMT_DEADLINE_SEC
    last_error: str | None = None

    with httpx.Client(auth=(user, password), timeout=5.0) as client:
        for attempt in range(_RABBITMQ_MGMT_MAX_ATTEMPTS):
            try:
                vhost_resp = client.put(f"{mgmt_base}/vhosts/{vhost_quoted}")
                if vhost_resp.status_code not in (200, 201, 204):
                    msg = (
                        f"Failed to ensure RabbitMQ test vhost '{vhost}' via Management API: "
                        f"HTTP {vhost_resp.status_code} {vhost_resp.text}"
                    )
                    if vhost_resp.status_code in _RABBITMQ_MGMT_TRANSIENT_STATUSES:
                        last_error = msg
                    else:
                        raise RuntimeError(msg)
                else:
                    perm_resp = client.put(
                        f"{mgmt_base}/permissions/{vhost_quoted}/{user_quoted}",
                        json={"configure": ".*", "write": ".*", "read": ".*"},
                    )
                    if perm_resp.status_code in (200, 201, 204):
                        return
                    msg = (
                        f"Failed to grant RabbitMQ permissions on vhost '{vhost}' for '{user}': "
                        f"HTTP {perm_resp.status_code} {perm_resp.text}"
                    )
                    if perm_resp.status_code in _RABBITMQ_MGMT_TRANSIENT_STATUSES:
                        last_error = msg
                    else:
                        raise RuntimeError(msg)
            except httpx.HTTPError as exc:
                last_error = f"RabbitMQ Management API request failed for vhost '{vhost}': {exc}"

            remaining = deadline - time.monotonic()
            if attempt + 1 >= _RABBITMQ_MGMT_MAX_ATTEMPTS or remaining <= 0:
                break
            time.sleep(min(0.5 * (1.5**attempt), 3.0, remaining))

    raise RuntimeError(last_error or f"Failed to ensure RabbitMQ test vhost '{vhost}'")


@pytest.fixture(scope="session")
def migration_test_db_dsn() -> str:
    return _resolve_migration_test_db_dsn()


@pytest.fixture(scope="session")
def ops_test_db_dsn(migration_test_db_dsn: str) -> str:
    return _resolve_ops_test_db_dsn(migration_test_db_dsn)


@pytest.fixture(scope="session")
def knowledge_test_db_dsn(migration_test_db_dsn: str) -> str:
    return _resolve_knowledge_test_db_dsn(migration_test_db_dsn)


@pytest.fixture(scope="session")
def mcp_readonly_test_dsn(migration_test_db_dsn: str) -> str:
    return _resolve_mcp_readonly_test_db_dsn(migration_test_db_dsn)


@pytest.fixture(scope="session")
def redis_test_url() -> str:
    return _resolve_redis_test_url()


_ENSURED_RABBITMQ_VHOSTS: set[str] = set()


@pytest.fixture(scope="session")
def rabbitmq_test_url() -> str:
    url = _resolve_rabbitmq_test_url()
    if url not in _ENSURED_RABBITMQ_VHOSTS:
        _ensure_rabbitmq_test_vhost(url)
        _ENSURED_RABBITMQ_VHOSTS.add(url)
    return url


_MIGRATED_TEST_DSNS: set[str] = set()


@pytest_asyncio.fixture(scope="function")
async def migrated_test_db(migration_test_db_dsn: str, ops_test_db_dsn: str) -> str:
    if migration_test_db_dsn not in _MIGRATED_TEST_DSNS:
        from migrations.runner import apply_migrations

        await apply_migrations(migration_test_db_dsn)
        _MIGRATED_TEST_DSNS.add(migration_test_db_dsn)
    async with (
        await psycopg.AsyncConnection.connect(
            migration_test_db_dsn,
            autocommit=True,
            prepare_threshold=None,
        ) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(_TRUNCATE_TABLES_SQL)
    return ops_test_db_dsn


@pytest_asyncio.fixture(scope="function")
async def clean_redis_test_db(redis_test_url: str) -> AsyncIterator[str]:
    client = redis_asyncio.Redis.from_url(
        redis_test_url,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
        decode_responses=True,
    )
    try:
        await client.flushdb()
        yield redis_test_url
    finally:
        await client.flushdb()
        await client.aclose()


@pytest_asyncio.fixture(scope="function")
async def clean_rabbitmq_test_vhost(rabbitmq_test_url: str) -> AsyncIterator[str]:
    from app.shared.broker.rabbitmq import purge_knowledge_queues

    await purge_knowledge_queues(rabbitmq_test_url)
    try:
        yield rabbitmq_test_url
    finally:
        await purge_knowledge_queues(rabbitmq_test_url)
