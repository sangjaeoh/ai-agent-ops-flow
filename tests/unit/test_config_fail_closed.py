from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
import yaml
from pydantic import ValidationError

from db_migrations.runner import _MigrationSettings, validate_migration_dsn
from knowledge_common.config import (
    KnowledgeWorkerSettings,
    RetrievalSettings,
    validate_retrieval_settings,
    validate_worker_settings,
)
from ops_api.chat.repository import list_chat_history
from ops_api.chat.sse import compute_recursion_limit
from ops_api.infra.llm import ModelRouter
from ops_api.infra.mcp_client import McpClient
from ops_api.infra.retrieval_client import RetrievalClient
from ops_api.policies.service import list_active_policies
from ops_common.config import OpsSettings, RelaySettings, validate_relay_settings
from shared.runtime import config as shared_config
from shared.runtime.config import (
    AMQP_DSN_SCHEMES,
    PG_DSN_SCHEMES,
    REDIS_DSN_SCHEMES,
    BaseServiceSettings,
    validate_connection_url,
    validate_http_url,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
MCP_PYTHON = ROOT_DIR / "backend" / "ops" / "mcp" / ".venv" / "bin" / "python"


class TestAppEnvAndDsnValidation:
    def test_app_env_and_connection_url_validation(self) -> None:
        assert BaseServiceSettings(_env_file=None, app_env="  PRODUCTION ").app_env == "production"
        assert BaseServiceSettings(_env_file=None, app_env=" Local ").app_env == "local"
        for bad_env in ("prod", "staging", "dev", ""):
            with pytest.raises(ValidationError):
                BaseServiceSettings(_env_file=None, app_env=bad_env)

        secret_like = "super-secret-leak-check"
        for bad_url in (
            "",
            "   ",
            "not-a-url",
            f"http://ops_api_rw:{secret_like}@postgres:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@[bad/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:notaport/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:0/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:65536/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@bad host:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres\n:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432/ops_flow\n",
            f" postgresql://ops_api_rw:{secret_like}@postgres:5432/ops_flow ",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432/ops_flow ",
            f"postgresql://ops_api_rw:{secret_like}@postgres:/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@[::1]:/ops_flow",
            f"POSTGRESQL://ops_api_rw:{secret_like}@postgres:5432/ops_flow",
            f"Postgres://ops_api_rw:{secret_like}@postgres:5432/ops_flow",
            f"PostgreSQL+psycopg://ops_api_rw:{secret_like}@postgres:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@extra:notaport@postgres:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@extra:@postgres:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432#frag",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432#",
            f"postgresql://ops_api_rw:{secret_like}@postgres\\evil:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres\u200b:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres\x80:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432/ops_flow\ufeff",
            f"postgresql://ops_api_rw:{secret_like}@[v1.a]:5432/ops_flow",
        ):
            with pytest.raises(RuntimeError, match="OPS_DB_DSN") as exc_info:
                validate_connection_url("OPS_DB_DSN", bad_url, allowed_schemes=PG_DSN_SCHEMES)
            assert secret_like not in str(exc_info.value)

        for bad_amqp in (
            f" amqp://ops_flow:{secret_like}@rabbitmq:5672/ops_flow ",
            f"amqp://ops_flow:{secret_like}@rabbitmq:/ops_flow",
            f"amqp://ops_flow:{secret_like}@[::1]:/ops_flow",
            f"AMQP://ops_flow:{secret_like}@rabbitmq:5672/ops_flow",
            f"amqp://ops_flow:{secret_like}@extra@rabbitmq:5672/ops_flow",
            f"amqp://ops_flow:{secret_like}@rabbitmq\\evil:5672/ops_flow",
            f"amqp://ops_flow:{secret_like}@rabbitmq\u200b:5672/ops_flow",
            f"amqp://ops_flow:{secret_like}@rabbitmq\x80:5672/ops_flow",
            f"amqp://ops_flow:{secret_like}@rabbitmq:5672/ops_flow#frag",
        ):
            with pytest.raises(RuntimeError, match="RABBITMQ_URL") as exc_info:
                validate_connection_url("RABBITMQ_URL", bad_amqp, allowed_schemes=AMQP_DSN_SCHEMES)
            assert secret_like not in str(exc_info.value)

        for bad_redis in (
            f" redis://:{secret_like}@redis:6379/0 ",
            f"redis://:{secret_like}@redis:/0",
            f"redis://:{secret_like}@[::1]:/0",
            f"REDIS://:{secret_like}@redis:6379/0",
            f"redis://:{secret_like}@extra@redis:6379/0",
            f"redis://:{secret_like}@redis\\evil:6379/0",
            f"redis://:{secret_like}@redis\x80:6379/0",
            f"redis://:{secret_like}@redis:6379/0#frag",
        ):
            with pytest.raises(RuntimeError, match="REDIS_LOCK_URL") as exc_info:
                validate_connection_url("REDIS_LOCK_URL", bad_redis, allowed_schemes=REDIS_DSN_SCHEMES)
            assert secret_like not in str(exc_info.value)

        for bad_http in (
            "",
            "   ",
            "ftp://litellm:4000",
            "http://:8000",
            "http://litellm:notaport/v1",
            "http://litellm:0/v1",
            "http://bad host:4000/v1",
            "http://litellm:4000/v1\n",
            " https://[::1]:4000/v1 ",
            "https://[::1]:4000/v1 ",
            " http://litellm:4000/v1",
            "http://litellm:/v1",
            "http://[::1]:/v1",
            "HTTP://litellm:4000/v1",
            "HTTPS://[::1]:4000/v1",
            "http://[v1.a]:4000/v1",
            "http://litellm\u200b:4000/v1",
            "http://litellm\x80:4000/v1",
            "http://litellm:4000/v1\ufeff",
            "http://evil.com\\@litellm:4000/v1",
            "http://u:p@ss@litellm:4000/v1",
            "http://litellm:4000/v1#frag",
            "http://litellm:4000/v1#",
        ):
            with pytest.raises(RuntimeError, match="LITELLM_LLM_BASE_URL"):
                validate_http_url("LITELLM_LLM_BASE_URL", bad_http)
        validate_http_url("LITELLM_LLM_BASE_URL", "https://[::1]:4000/v1")
        validate_http_url("LITELLM_LLM_BASE_URL", "https://[::1]/v1")
        validate_http_url("LITELLM_LLM_BASE_URL", "http://[2001:db8::]/v1")
        validate_http_url("LITELLM_LLM_BASE_URL", "http://[fe80::1%25eth0]:4000/v1")
        validate_http_url("LITELLM_LLM_BASE_URL", "https://hooks.local/ops?token=abc")

        for scheme in PG_DSN_SCHEMES:
            validate_connection_url(
                "OPS_DB_DSN",
                f"{scheme}://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow",
                allowed_schemes=PG_DSN_SCHEMES,
            )
        validate_connection_url(
            "OPS_DB_DSN",
            "postgresql://ops_api_rw:ops_rw_pass@[::1]/ops_flow",
            allowed_schemes=PG_DSN_SCHEMES,
        )
        validate_connection_url(
            "OPS_DB_DSN",
            "postgresql://ops_api_rw:@postgres/ops_flow",
            allowed_schemes=PG_DSN_SCHEMES,
        )
        for scheme in AMQP_DSN_SCHEMES:
            validate_connection_url(
                "RABBITMQ_URL",
                f"{scheme}://ops_flow:p%40ss%3A1@[::1]:5672/ops_flow",
                allowed_schemes=AMQP_DSN_SCHEMES,
            )
        for scheme in REDIS_DSN_SCHEMES:
            validate_connection_url(
                "REDIS_LOCK_URL",
                f"{scheme}://redis:6379/0",
                allowed_schemes=REDIS_DSN_SCHEMES,
            )

    def test_url_validator_driver_consistency_and_ops_mcp_parity(self) -> None:
        """`shared`와 독립 `ops-mcp`의 URL 검증 결과가 동일하고, 허용된 URL은 실제 드라이버 파서를 모두 통과함을 검증한다."""
        import aio_pika.connection
        import psycopg.conninfo
        import redis.asyncio as redis_asyncio
        from sqlalchemy.engine.url import make_url

        from shared.db.pool import create_langgraph_pool
        from shared.db.sqlalchemy import to_sqlalchemy_psycopg_dsn
        from shared.runtime.config import to_psycopg_dsn

        parity_vectors: list[tuple[str, list[str], bool]] = [
            ("postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow", list(PG_DSN_SCHEMES), True),
            ("postgres://ops_api_rw:ops_rw_pass@[::1]/ops_flow", list(PG_DSN_SCHEMES), True),
            ("postgresql+psycopg://ops_api_rw:@postgres/ops_flow", list(PG_DSN_SCHEMES), True),
            (" postgresql://ops_api_rw:pw@postgres:5432/ops_flow ", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@postgres:/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@[::1]:/ops_flow", list(PG_DSN_SCHEMES), False),
            ("POSTGRESQL://ops_api_rw:pw@postgres:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:p@ss:notaport@postgres:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@postgres:5432#frag", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@postgres:5432#", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@postgres\\evil:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@postgres\u200b:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@postgres\x80:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@[v1.a]:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@192.168.1.300:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@0177.0.0.1:5432/ops_flow", list(PG_DSN_SCHEMES), False),
            ("postgresql://ops_api_rw:pw@127.0.0.1:5432/ops_flow", list(PG_DSN_SCHEMES), True),
            ("https://[::1]:4000/v1", ["http", "https"], True),
            ("https://[::1]/v1", ["http", "https"], True),
            ("http://[2001:db8::]/v1", ["http", "https"], True),
            ("http://[fe80::1%25eth0]:4000/v1", ["http", "https"], True),
            ("http://127.0.0.1:4000/v1", ["http", "https"], True),
            ("http://192.168.1.300:8000/v1", ["http", "https"], False),
            ("http://0177.0.0.1:8000/v1", ["http", "https"], False),
            ("https://date.nager.at/api/v3", ["http", "https"], True),
            (" https://date.nager.at/api/v3 ", ["http", "https"], False),
            ("http://litellm:/v1", ["http", "https"], False),
            ("http://[::1]:/v1", ["http", "https"], False),
            ("HTTP://litellm:4000/v1", ["http", "https"], False),
            ("http://[v1.a]:4000/v1", ["http", "https"], False),
            ("http://litellm\u200b:4000/v1", ["http", "https"], False),
            ("http://litellm\x80:4000/v1", ["http", "https"], False),
            ("https://date.nager.at/api/v3\ufeff", ["http", "https"], False),
            ("http://evil.com\\@litellm:4000/v1", ["http", "https"], False),
            ("http://litellm:4000/v1#frag", ["http", "https"], False),
            ("amqp://ops_flow:p%40ss%3A1@[::1]:5672/ops_flow", list(AMQP_DSN_SCHEMES), True),
            ("amqp://ops_flow:pw@rabbitmq\\evil:5672/ops_flow", list(AMQP_DSN_SCHEMES), False),
            ("amqp://ops_flow:pw@rabbitmq\u200b:5672/ops_flow", list(AMQP_DSN_SCHEMES), False),
            ("redis://:secret@redis:6379/0", list(REDIS_DSN_SCHEMES), True),
            ("redis://:secret@redis:/0", list(REDIS_DSN_SCHEMES), False),
        ]

        shared_results: list[bool] = []
        for raw, schemes, expected in parity_vectors:
            actual = shared_config._is_valid_url_with_schemes(raw, allowed_schemes=tuple(schemes))
            assert actual is expected, f"Shared URL validation mismatch for {raw!r}: got {actual}, expected {expected}"
            shared_results.append(actual)
            if expected:
                if schemes == list(PG_DSN_SCHEMES):
                    make_url(to_sqlalchemy_psycopg_dsn(raw))
                    psycopg_dsn = to_psycopg_dsn(raw)
                    psycopg.conninfo.conninfo_to_dict(psycopg_dsn)
                    lg_pool = create_langgraph_pool(raw)
                    assert lg_pool.conninfo == psycopg_dsn
                elif schemes == ["http", "https"]:
                    httpx.URL(raw)
                elif schemes == list(AMQP_DSN_SCHEMES):
                    aio_pika.connection.make_url(raw)
                elif schemes == list(REDIS_DSN_SCHEMES):
                    redis_asyncio.Redis.from_url(raw)

        assert MCP_PYTHON.exists(), f"Expected independent ops-mcp venv at {MCP_PYTHON}. Run 'make setup' first."
        minimal_env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT") if k in os.environ}
        probe = (
            "import json, sys\n"
            "from ops_mcp.core.config import _is_valid_url\n"
            "from ops_mcp.tools.external import is_valid_url\n"
            "vectors = json.loads(sys.stdin.read())\n"
            "ext = [is_valid_url(raw, allowed_schemes=tuple(schemes)) for raw, schemes in vectors]\n"
            "cfg = [_is_valid_url(raw, allowed_schemes=tuple(schemes)) for raw, schemes in vectors]\n"
            "print(json.dumps({'ext': ext, 'cfg': cfg}))\n"
        )
        proc = subprocess.run(
            [str(MCP_PYTHON), "-c", probe],
            cwd=str(ROOT_DIR),
            env=minimal_env,
            input=json.dumps([[raw, schemes] for raw, schemes, _ in parity_vectors]),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        mcp_results = json.loads(proc.stdout.strip().splitlines()[-1])
        assert mcp_results["ext"] == shared_results
        assert mcp_results["cfg"] == shared_results


class TestServiceFailClosedMatrix:
    def test_ops_settings_defaults_and_startup_bounds(self) -> None:
        base = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        assert base.llm_chat_alias == "ops-chat"
        assert base.chat_history_window_turns == 8
        assert base.lock_ttl_ms == 120_000
        base.validate_startup()

        for field, val, pattern in (
            ("ops_db_dsn", "", "OPS_DB_DSN"),
            ("ops_db_dsn", "mysql://ops_api_rw:secret@db:3306/ops", "OPS_DB_DSN"),
            ("redis_lock_url", "   ", "REDIS_LOCK_URL"),
            ("redis_lock_url", "http://:secret@redis:6379/0", "REDIS_LOCK_URL"),
            ("chat_history_window_turns", 0, "CHAT_HISTORY_WINDOW_TURNS"),
            ("lock_ttl_ms", 0, "LOCK_TTL_MS"),
            ("sse_drain_timeout_sec", 73, "Total shutdown budget"),
            ("max_iterations", 11, "MAX_ITERATIONS"),
            ("internal_api_token", "   ", "INTERNAL_API_TOKEN"),
            ("litellm_llm_base_url", "ftp://bad", "LITELLM_LLM_BASE_URL"),
            ("litellm_llm_base_url", "http://:4000/v1", "LITELLM_LLM_BASE_URL"),
            ("retrieval_service_url", "", "RETRIEVAL_SERVICE_URL"),
            ("retrieval_read_timeout_sec", float("nan"), "RETRIEVAL_READ_TIMEOUT_SEC"),
            ("mcp_retry_cooldown_sec", -0.1, "MCP_RETRY_COOLDOWN_SEC"),
        ):
            with pytest.raises(RuntimeError, match=pattern):
                base.model_copy(update={field: val}).validate_startup()

        with pytest.raises(RuntimeError, match="MCP_SERVER_URL"):
            base.model_copy(update={"mcp_enabled": True, "mcp_server_url": "bad-url"}).validate_startup()
        with pytest.raises(RuntimeError, match="MCP_API_TOKEN"):
            base.model_copy(update={"mcp_enabled": True, "mcp_api_token": "   "}).validate_startup()
        base.model_copy(update={"mcp_enabled": False, "mcp_api_token": ""}).validate_startup()
        with pytest.raises(RuntimeError, match="LANGFUSE_BASE_URL"):
            base.model_copy(
                update={"langfuse_public_key": "pk-test", "langfuse_base_url": "bad-url"}
            ).validate_startup()

        # APP_ENV=production allows default dev settings without blocking startup
        prod = OpsSettings(_env_file=None, app_env="production", mcp_enabled=True)
        prod.validate_startup()
        with pytest.raises(RuntimeError, match="INTERNAL_API_TOKEN"):
            prod.model_copy(update={"internal_api_token": ""}).validate_startup()
        with pytest.raises(RuntimeError, match="MCP_API_TOKEN"):
            prod.model_copy(update={"mcp_api_token": "   "}).validate_startup()

    def test_worker_retrieval_relay_migration_and_mcp_fail_closed(self) -> None:
        # APP_ENV=production allows default settings across all services
        worker = KnowledgeWorkerSettings(_env_file=None, app_env="production")
        validate_worker_settings(worker)
        with pytest.raises(RuntimeError, match="CHUNK_OVERLAP"):
            validate_worker_settings(
                KnowledgeWorkerSettings(_env_file=None, app_env="local", max_chunk_chars=100, chunk_overlap=100)
            )
        for bad_rmq in ("", "http://rabbitmq:5672/ops_flow", "amqp:///ops_flow", "amqp://bad host:5672/ops_flow"):
            with pytest.raises(RuntimeError, match="RABBITMQ_URL"):
                validate_worker_settings(
                    KnowledgeWorkerSettings(_env_file=None, app_env="production", rabbitmq_url=bad_rmq)
                )
        with pytest.raises(RuntimeError, match="KNOWLEDGE_DB_DSN"):
            validate_worker_settings(
                KnowledgeWorkerSettings(_env_file=None, app_env="production", knowledge_db_dsn="mysql://u:p@db/k")
            )

        retrieval = RetrievalSettings(_env_file=None, app_env="production", allow_eval_search_mode=True)
        validate_retrieval_settings(retrieval)
        with pytest.raises(RuntimeError, match="RERANK_TOP_K"):
            validate_retrieval_settings(RetrievalSettings(_env_file=None, app_env="local", rerank_top_k=30))
        with pytest.raises(RuntimeError, match="INTERNAL_API_TOKEN"):
            validate_retrieval_settings(
                RetrievalSettings(_env_file=None, app_env="production", internal_api_token="   ")
            )
        with pytest.raises(RuntimeError, match="KNOWLEDGE_DB_DSN"):
            validate_retrieval_settings(RetrievalSettings(_env_file=None, app_env="production", knowledge_db_dsn="   "))

        relay = RelaySettings(_env_file=None, app_env="production")
        validate_relay_settings(relay)
        for relay_field, relay_val, relay_pattern in (
            ("ops_db_dsn", "http://postgres:5432/ops_flow", "OPS_DB_DSN"),
            ("batch_size", 0, "BATCH_SIZE"),
            ("poll_interval_sec", float("nan"), "POLL_INTERVAL_SEC"),
            ("poll_interval_sec", 0.0, "POLL_INTERVAL_SEC"),
            ("backoff_min_sec", -1.0, "BACKOFF_MIN_SEC"),
            ("backoff_max_sec", float("inf"), "BACKOFF_MAX_SEC"),
            ("rabbitmq_url", "http://rabbitmq:5672", "RABBITMQ_URL"),
        ):
            with pytest.raises(RuntimeError, match=relay_pattern):
                validate_relay_settings(RelaySettings(_env_file=None, app_env="local", **{relay_field: relay_val}))
        with pytest.raises(RuntimeError, match="BACKOFF_MIN_SEC"):
            validate_relay_settings(
                RelaySettings(_env_file=None, app_env="local", backoff_min_sec=5.0, backoff_max_sec=2.0)
            )

        mig_prod = _MigrationSettings(_env_file=None, app_env="production")
        validate_migration_dsn(mig_prod, "postgresql://postgres:postgres@postgres:5432/ops_flow")
        for bad_dsn in ("", "mysql://postgres:postgres@postgres:3306/ops_flow", "postgresql:///ops_flow"):
            with pytest.raises(RuntimeError, match="MIGRATION_DB_DSN"):
                validate_migration_dsn(mig_prod, bad_dsn)

        assert MCP_PYTHON.exists(), f"Expected independent ops-mcp venv at {MCP_PYTHON}. Run 'make setup' first."
        minimal_env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT") if k in os.environ}
        res_bad_env = subprocess.run(
            [
                str(MCP_PYTHON),
                "-c",
                "from ops_mcp.core.config import McpServerSettings, validate_mcp_settings; validate_mcp_settings(McpServerSettings(_env_file=None))",
            ],
            cwd=str(ROOT_DIR),
            env={**minimal_env, "APP_ENV": "prod"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_bad_env.returncode != 0

        res_prod_ok = subprocess.run(
            [
                str(MCP_PYTHON),
                "-c",
                "from ops_mcp.core.config import McpServerSettings, validate_mcp_settings; validate_mcp_settings(McpServerSettings(_env_file=None))",
            ],
            cwd=str(ROOT_DIR),
            env={**minimal_env, "APP_ENV": "production"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_prod_ok.returncode == 0, res_prod_ok.stderr


class TestRuntimeContractsComposeAndStaticHygiene:
    async def test_pool_budget_router_timeouts_and_db_limits(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        ops = OpsSettings(_env_file=None, app_env="local", llm_read_timeout_sec=62.5)
        worker = KnowledgeWorkerSettings(_env_file=None, app_env="local")
        retrieval = RetrievalSettings(_env_file=None, app_env="local")
        relay = RelaySettings(_env_file=None, app_env="local")
        total_1x = (
            ops.ops_db_pool_size
            + ops.ops_db_max_overflow
            + ops.langgraph_pool_max_size
            + worker.knowledge_db_pool_size
            + worker.knowledge_db_max_overflow
            + retrieval.knowledge_pool_max_size
            + relay.relay_db_pool_size
            + relay.relay_db_max_overflow
            + 4
        )
        assert total_1x == 34 and total_1x < 47

        router = ModelRouter(ops)
        try:
            model = router.get_chat_model()
            assert model.model_name == "ops-chat"
            assert router._get_http_client().timeout.read == 62.5
            assert model.request_timeout == 62.5
        finally:
            await router.aclose()

        assert compute_recursion_limit(3) == 25 and compute_recursion_limit(5) == 30
        fake_now = datetime(2026, 5, 1, 16, 0, 0, tzinfo=UTC).astimezone(shared_config.KST)
        monkeypatch.setattr(shared_config, "now_kst", lambda: fake_now)
        assert shared_config.today_kst() == date(2026, 5, 2)

        client = RetrievalClient(base_url="http://knowledge-api:8002", internal_api_token="tok")
        assert client._timeout.read == 16.0 and client._sync_status_timeout.read == 5.0
        await client.aclose()

        mcp = McpClient(server_url="http://mcp:8001/mcp", api_token="tok", enabled=True, empty_tools_retry_sec=60.0)
        calls = 0

        class _EmptyMcp:
            async def get_tools(self) -> list[Any]:
                nonlocal calls
                calls += 1
                return []

        mcp._client = _EmptyMcp()  # type: ignore[assignment]
        assert await mcp.get_tools() == [] and await mcp.get_tools() == [] and calls == 1

        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        from shared.contracts.ids import new_uuidv7

        row = SimpleNamespace(
            id=new_uuidv7(),
            turn_id=new_uuidv7(),
            role="user",
            content="msg",
            trace_id="a" * 32,
            sources_json=[],
            latency_ms=None,
            created_at=datetime(2026, 5, 1, tzinfo=UTC),
        )
        pol_row = SimpleNamespace(
            id=new_uuidv7(),
            revision_id=new_uuidv7(),
            doc_code="POL-1",
            title="P",
            version=1,
            content_md="#",
            effective_date=date(2026, 1, 1),
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        class _Sess:
            def __init__(self, rows: list[Any], *, total_count: int = 1) -> None:
                self._rows = rows
                self._total_count = total_count

            @asynccontextmanager
            async def begin(self) -> Any:
                yield self

            async def execute(self, _stmt: Any) -> Any:
                rows = self._rows
                total = self._total_count
                return SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: rows),
                    all=lambda: rows,
                    scalar_one=lambda: total,
                )

        @asynccontextmanager
        async def _pol_sf() -> Any:
            yield _Sess([pol_row], total_count=1)

        with caplog.at_level("WARNING"):
            hist_rows, _anchor, has_more = await list_chat_history(_Sess([row, row]), new_uuidv7(), limit=1)  # type: ignore[arg-type]
            assert len(hist_rows) == 1
            assert has_more is True
            pol_page = await list_active_policies(_pol_sf, page=1, size=1)  # type: ignore[arg-type]
            assert len(pol_page.items) == 1
            assert pol_page.total_items == 1

        from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

        from knowledge_api.main import create_retrieval_app
        from knowledge_api.sync import router as sync_router
        from knowledge_api.system import router as retrieval_system_router
        from shared.contracts.retrieval import KnowledgeSyncStatusResponse, ServingSyncCounts, WorkerSyncCounts

        captured_sync_kwargs: dict[str, Any] = {}

        async def _fake_sync_status(
            session_factory: Any,
            *,
            status_filter: str = "all",
            page: int = 1,
            size: int = 20,
            statement_timeout_ms: int = 3000,
        ) -> KnowledgeSyncStatusResponse:
            captured_sync_kwargs["session_factory"] = session_factory
            captured_sync_kwargs["status_filter"] = status_filter
            captured_sync_kwargs["page"] = page
            captured_sync_kwargs["size"] = size
            captured_sync_kwargs["statement_timeout_ms"] = statement_timeout_ms
            return KnowledgeSyncStatusResponse(
                worker_counts=WorkerSyncCounts(),
                serving_counts=ServingSyncCounts(),
                items=[],
                page=page,
                size=size,
                total_items=0,
                total_pages=0,
                has_next=False,
                has_prev=False,
            )

        async def _fake_unhealthy_engine(_engine: Any) -> tuple[bool, str | None]:
            return False, "database_unavailable"

        class _PoolSaturatedRetriever:
            async def search(self, _query: str, *, top_k: int = 5, mode: Any = "hybrid_rerank") -> Any:
                del top_k, mode
                raise SQLAlchemyTimeoutError("QueuePool limit reached")

        monkeypatch.setattr(sync_router, "get_knowledge_sync_status", _fake_sync_status)
        monkeypatch.setattr(retrieval_system_router, "check_engine_health", _fake_unhealthy_engine)
        ret_settings = RetrievalSettings(
            _env_file=None,
            app_env="local",
            internal_api_token="sync-timeout-tok",
            db_statement_timeout_ms=1234,
        )
        ret_app = create_retrieval_app(
            settings=ret_settings,
            retriever=_PoolSaturatedRetriever(),
            open_db_pool=False,
        )
        fake_session_factory = object()
        async with ret_app.router.lifespan_context(ret_app):
            ret_app.state.runtime.knowledge_session_factory = fake_session_factory
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ret_app), base_url="http://test") as client:
                sync_resp = await client.get(
                    "/v1/sync-status",
                    params={"status": "issues", "page": 2, "size": 7},
                    headers={"Authorization": "Bearer sync-timeout-tok"},
                )
                ready_resp = await client.get("/ready")
                pool_timeout_resp = await client.post(
                    "/v1/search",
                    json={"query": "경비 한도", "top_k": 5, "mode": "hybrid_rerank"},
                    headers={"Authorization": "Bearer sync-timeout-tok"},
                )
        assert sync_resp.status_code == 200
        assert captured_sync_kwargs == {
            "session_factory": fake_session_factory,
            "status_filter": "issues",
            "page": 2,
            "size": 7,
            "statement_timeout_ms": 1234,
        }
        assert ready_resp.status_code == 503
        assert ready_resp.json() == {"status": "not_ready", "knowledge_db": "error"}
        assert pool_timeout_resp.status_code == 503
        assert pool_timeout_resp.headers.get("retry-after") == "5"
        assert pool_timeout_resp.json()["code"] == "db_pool_exhausted"

    def test_compose_env_example_parity_and_static_xss_emp001_hygiene(self) -> None:
        from ops_api.posts.schemas import PostCategory
        from shared.contracts.events import EventPayloadTooLargeError
        from shared.runtime.version import APP_VERSION
        from tools import prepare_infinity_onnx, seed_data

        root_pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
        member_paths = [*root_pyproject["tool"]["uv"]["workspace"]["members"], "backend/ops/mcp"]
        for member in member_paths:
            member_cfg = tomllib.loads((ROOT_DIR / member / "pyproject.toml").read_text(encoding="utf-8"))
            assert APP_VERSION == member_cfg["project"]["version"], f"Version mismatch in {member}/pyproject.toml"
        assert prepare_infinity_onnx.DEFAULT_OUTPUT_DIR == ROOT_DIR / ".cache" / "infinity_onnx"
        assert "(100 KiB)" in str(EventPayloadTooLargeError(150_000, max_bytes=102_400))
        assert callable(seed_data.resolve_default_api_url)

        compose_raw = (ROOT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        env_example_raw = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
        for raw_literal in (":ops_rw_pass@", ":knowledge_rw_pass@", ":mcp_ro_pass@", ":ops_flow_pass@", ":postgres@"):
            assert raw_literal not in compose_raw

        compose = yaml.safe_load(compose_raw)
        services = compose["services"]
        python_dockerfile = (ROOT_DIR / "infra" / "docker" / "python.Dockerfile").read_text(encoding="utf-8")
        mcp_dockerfile = (ROOT_DIR / "backend" / "ops" / "mcp" / "Dockerfile").read_text(encoding="utf-8")
        for expected_cmd in (
            'CMD ["python", "-m", "ops_api.server"]',
            'CMD ["python", "-m", "ops_outbox_publisher.main"]',
            'CMD ["python", "-m", "knowledge_api.main"]',
            'CMD ["python", "-m", "knowledge_index_worker.main"]',
            'CMD ["python", "-m", "db_migrations.runner"]',
        ):
            assert expected_cmd in python_dockerfile
        assert 'CMD ["python", "-m", "ops_mcp.server"]' in mcp_dockerfile

        assert services["ops-api"]["build"]["target"] == "ops-api"
        assert services["outbox-publisher"]["build"]["target"] == "outbox-publisher"
        assert services["index-worker"]["build"]["target"] == "index-worker"
        assert services["knowledge-api"]["build"]["target"] == "knowledge-api"
        assert services["migration"]["build"]["target"] == "db-migrations"
        assert services["ops-mcp"]["build"]["context"] == "./backend/ops/mcp"
        assert services["web"]["build"]["context"] == "./frontend/web"
        assert services["ops-api"]["ports"] == ["${API_BIND_ADDR:-127.0.0.1}:${API_HOST_PORT:-8000}:8000"]
        assert services["web"]["ports"] == ["${WEB_BIND_ADDR:-127.0.0.1}:${WEB_HOST_PORT:-3000}:3000"]
        assert services["web"]["environment"]["API_INTERNAL_URL"] == "${DOCKER_API_INTERNAL_URL:-http://ops-api:8000}"
        assert (
            services["ops-api"]["environment"]["RETRIEVAL_SERVICE_URL"]
            == "${DOCKER_RETRIEVAL_SERVICE_URL:-http://knowledge-api:8002}"
        )
        assert (
            services["ops-api"]["environment"]["MCP_SERVER_URL"] == "${DOCKER_MCP_SERVER_URL:-http://ops-mcp:8001/mcp}"
        )
        assert services["knowledge-api"]["environment"]["ALLOW_EVAL_SEARCH_MODE"] == "${ALLOW_EVAL_SEARCH_MODE:-false}"

        referenced_vars = set(re.findall(r"\$\{([A-Z0-9_]+)", compose_raw))
        declared_vars = set(re.findall(r"^#?\s*([A-Z0-9_]+)=", env_example_raw, flags=re.MULTILINE))
        non_docker_vars = {
            v
            for v in referenced_vars
            if not v.startswith("DOCKER_") and v not in {"RELAY_HEARTBEAT_PATH", "WORKER_HEARTBEAT_PATH"}
        }
        assert not (non_docker_vars - declared_vars)

        web_src_dir = ROOT_DIR / "frontend" / "web" / "src"
        web_files = sorted(p for p in web_src_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".ts", ".tsx"})
        assert web_files
        forbidden_dom_sinks = (
            "dangerouslySetInnerHTML",
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
        )
        for file_path in web_files:
            content = file_path.read_text(encoding="utf-8")
            assert "EMP-001" not in content, f"Hardcoded EMP-001 found in {file_path}"
            for sink in forbidden_dom_sinks:
                assert sink not in content, f"Forbidden DOM sink '{sink}' found in {file_path}"

        assert MCP_PYTHON.exists(), f"Expected independent ops-mcp venv at {MCP_PYTHON}. Run 'make setup' first."
        probe = subprocess.run(
            [
                str(MCP_PYTHON),
                "-c",
                "import json; from ops_mcp.tools.rdb import ALLOWED_BOARD_CATEGORIES; print(json.dumps(sorted(ALLOWED_BOARD_CATEGORIES)))",
            ],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0
        assert json.loads(probe.stdout) == sorted(get_args(PostCategory))

    def test_default_seed_users_have_two_members_one_operator_and_valid_actor(self) -> None:
        from tools import seed_data

        users = json.loads((seed_data.DEFAULT_SEED_DIR / "users.json").read_text(encoding="utf-8"))
        employees = json.loads((seed_data.DEFAULT_SEED_DIR / "employees.json").read_text(encoding="utf-8"))
        emp_codes = {emp["emp_code"] for emp in employees}

        assert len(users) == 3
        assert len({u["user_key"] for u in users}) == 3
        assert sum(1 for u in users if u["actor_role"] == "MEMBER") == 2
        assert sum(1 for u in users if u["actor_role"] == "OPERATOR") == 1
        assert all(u["status"] == "ACTIVE" for u in users)
        assert all(u["emp_code"] is None or u["emp_code"] in emp_codes for u in users)

        seed_actor = next((u for u in users if u["user_key"] == seed_data._SEED_ACTOR_USER_KEY), None)
        assert seed_actor is not None
        assert seed_actor["actor_role"] == "OPERATOR"
        assert seed_actor["status"] == "ACTIVE"

    def test_alembic_ini_resolves_db_migrations_package_from_standalone_directory(self, tmp_path: Path) -> None:
        """컨테이너(`/app/alembic.ini`)처럼 인접 `src/db_migrations`가 없는 디렉터리에서도 `alembic.ini`가 패키지를 해석함을 검증한다."""
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        src_ini = ROOT_DIR / "db" / "migrations" / "alembic.ini"
        copied_ini = tmp_path / "alembic.ini"
        copied_ini.write_text(src_ini.read_text(encoding="utf-8"), encoding="utf-8")

        script_dir = ScriptDirectory.from_config(Config(str(copied_ini)))
        assert Path(script_dir.dir).resolve() == (ROOT_DIR / "db" / "migrations" / "src" / "db_migrations").resolve()
        assert script_dir.get_heads() == ["0001_v0_1_0_initial"]
