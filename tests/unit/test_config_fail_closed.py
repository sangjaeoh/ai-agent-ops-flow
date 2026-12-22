from __future__ import annotations

import os
import re
import subprocess
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml
from pydantic import ValidationError

from app.knowledge.config import (
    KnowledgeWorkerSettings,
    RetrievalSettings,
    validate_retrieval_settings,
    validate_worker_settings,
)
from app.ops.chat.sse import compute_recursion_limit
from app.ops.config import OpsSettings
from app.ops.domain.repository import list_active_policies, list_chat_history
from app.ops.llm import ModelRouter
from app.ops.mcp_client import McpClient
from app.ops.retrieval_client import RetrievalClient
from app.relay.config import RelaySettings, validate_relay_settings
from app.shared import config as shared_config
from app.shared.config import (
    BaseServiceSettings,
    validate_production_dsn,
    validate_production_redis_url,
)
from migrations.runner import _MigrationSettings, validate_migration_dsn

ROOT_DIR = Path(__file__).resolve().parents[2]
MCP_PYTHON = ROOT_DIR / "mcp_server" / ".venv" / "bin" / "python"


class TestAppEnvAndDsnValidation:
    def test_app_env_normalizes_and_rejects_typos(self) -> None:
        assert BaseServiceSettings(_env_file=None, app_env="  PRODUCTION ").is_production is True
        assert BaseServiceSettings(_env_file=None, app_env=" Local ").is_production is False

        for bad_env in ("prod", "staging", "dev", ""):
            with pytest.raises(ValidationError):
                BaseServiceSettings(_env_file=None, app_env=bad_env)

    def test_production_dsn_rejects_default_encoded_and_never_leaks_credentials(self) -> None:
        secret_like = "dev-super-secret-leak-check"
        bad_urls = (
            "",
            "not-a-url",
            "postgresql://ops_api_rw@postgres:5432/ops_flow",
            "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow",
            "postgresql://ops_api_rw:ops%5Frw%5Fpass@postgres:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432/ops_flow",
        )
        for bad_url in bad_urls:
            with pytest.raises(RuntimeError) as exc_info:
                validate_production_dsn(
                    "OPS_DB_DSN",
                    bad_url,
                    allowed_schemes=("postgresql", "postgres"),
                )
            msg = str(exc_info.value)
            assert "OPS_DB_DSN" in msg
            assert secret_like not in msg
            assert "ops_rw_pass" not in msg

        validate_production_dsn(
            "OPS_DB_DSN",
            "postgresql://ops_api_rw:Str0ng%40Pass%3A99@db.prod.internal:5432/ops_flow",
            allowed_schemes=("postgresql", "postgres"),
        )

    def test_production_redis_url_rejects_default_local_and_dev_password(self) -> None:
        for bad_url in (
            "",
            "http://redis:6379/0",
            "redis://redis:6379/0",
            "redis://redis:6379/0/",
            "redis://redis:6379/1",
            "redis://10.0.0.5:6379/0",
            "redis://:@redis:6379/0",
            "redis://:dev-redis-pass@redis:6379/0",
            "redis://:ops_rw_pass@redis:6379/0",
            "rediss://:dev-tls-pass@cache.prod.internal:6379/0",
            "rediss://:ops_rw_pass@cache.prod.internal:6379/0",
        ):
            with pytest.raises(RuntimeError, match="REDIS_LOCK_URL"):
                validate_production_redis_url("REDIS_LOCK_URL", bad_url)

        validate_production_redis_url("REDIS_LOCK_URL", "redis://:Str0ngRedis99@redis:6379/0")
        validate_production_redis_url("REDIS_LOCK_URL", "rediss://cache.prod.internal:6379/0")
        validate_production_redis_url("REDIS_LOCK_URL", "rediss://:Str0ngRedis99@cache.prod.internal:6379/0")


class TestServiceFailClosedMatrix:
    def test_ops_settings_common_and_production_invariants(self) -> None:
        base = OpsSettings(
            _env_file=None,
            app_env="local",
            lock_ttl_ms=30_000,
            lock_heartbeat_interval_sec=10.0,
            lock_safety_margin_sec=5.0,
        )
        base.validate_startup()

        # Lock TTL must exceed heartbeat + safety margin in ALL environments
        with pytest.raises(RuntimeError, match="LOCK_TTL_MS"):
            base.model_copy(update={"lock_ttl_ms": 15_000}).validate_startup()

        # Shutdown budget must fit within 85s cap (< 90s stop_grace_period)
        with pytest.raises(RuntimeError, match="Total shutdown budget"):
            base.model_copy(update={"sse_drain_timeout_sec": 70}).validate_startup()

        # max_iterations upper bound
        with pytest.raises(RuntimeError, match="MAX_ITERATIONS"):
            base.model_copy(update={"max_iterations": 11}).validate_startup()

        # Production rejects default OPS_DB_DSN and default REDIS_LOCK_URL
        prod = OpsSettings(
            _env_file=None,
            app_env="production",
            default_user_id="",
            admin_api_key="prod-admin-secret",
            internal_api_token="prod-internal-secret",
            litellm_master_key="prod-litellm-secret",
            mcp_enabled=False,
            ops_db_dsn="postgresql://ops_api_rw:Str0ngOps99@db.prod.internal:5432/ops_flow",
            redis_lock_url="redis://:Str0ngRedis99@redis.prod.internal:6379/0",
        )
        prod.validate_startup()

        with pytest.raises(RuntimeError, match="OPS_DB_DSN"):
            prod.model_copy(
                update={"ops_db_dsn": "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow"}
            ).validate_startup()
        with pytest.raises(RuntimeError, match="REDIS_LOCK_URL"):
            prod.model_copy(update={"redis_lock_url": "redis://redis:6379/0"}).validate_startup()

    def test_ops_settings_validates_service_urls_and_operational_bounds(self) -> None:
        base = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        base.validate_startup()

        # URL checks in validate_common_startup()
        for bad_url in ("", "not-a-url", "ftp://service.local:4000"):
            with pytest.raises(RuntimeError, match="LITELLM_LLM_BASE_URL"):
                base.model_copy(update={"litellm_llm_base_url": bad_url}).validate_startup()
            with pytest.raises(RuntimeError, match="RETRIEVAL_SERVICE_URL"):
                base.model_copy(update={"retrieval_service_url": bad_url}).validate_startup()

        # MCP URL checked only when mcp_enabled=True
        base.model_copy(update={"mcp_enabled": False, "mcp_server_url": "bad-url"}).validate_startup()
        with pytest.raises(RuntimeError, match="MCP_SERVER_URL"):
            base.model_copy(update={"mcp_enabled": True, "mcp_server_url": "bad-url"}).validate_startup()

        # Langfuse URL checked only when public/secret key is configured
        base.model_copy(update={"langfuse_base_url": "bad-url"}).validate_startup()
        with pytest.raises(RuntimeError, match="LANGFUSE_BASE_URL"):
            base.model_copy(
                update={"langfuse_public_key": "pk-test", "langfuse_base_url": "bad-url"}
            ).validate_startup()

        # Positive finite timeouts & non-negative cooldowns
        with pytest.raises(RuntimeError, match="RETRIEVAL_CONNECT_TIMEOUT_SEC"):
            base.model_copy(update={"retrieval_connect_timeout_sec": 0.0}).validate_startup()
        with pytest.raises(RuntimeError, match="RETRIEVAL_READ_TIMEOUT_SEC"):
            base.model_copy(update={"retrieval_read_timeout_sec": float("nan")}).validate_startup()
        with pytest.raises(RuntimeError, match="MCP_POOL_TIMEOUT_SEC"):
            base.model_copy(update={"mcp_pool_timeout_sec": -1.0}).validate_startup()
        with pytest.raises(RuntimeError, match="MCP_RETRY_COOLDOWN_SEC"):
            base.model_copy(update={"mcp_retry_cooldown_sec": -0.1}).validate_startup()
        with pytest.raises(RuntimeError, match="MCP_EMPTY_TOOLS_RETRY_SEC"):
            base.model_copy(update={"mcp_empty_tools_retry_sec": float("inf")}).validate_startup()

        # Compression/pruning bounds
        with pytest.raises(RuntimeError, match="PRUNE_KEEP_MESSAGES"):
            base.model_copy(update={"prune_keep_messages": 1}).validate_startup()
        with pytest.raises(RuntimeError, match="PRUNE_TRIGGER_MESSAGES"):
            base.model_copy(update={"prune_keep_messages": 4, "prune_trigger_messages": 3}).validate_startup()
        with pytest.raises(RuntimeError, match="SIMPLE_PRUNE_THRESHOLD"):
            base.model_copy(update={"prune_trigger_messages": 6, "simple_prune_threshold": 5}).validate_startup()
        with pytest.raises(RuntimeError, match="MAX_SUMMARY_TOKENS"):
            base.model_copy(update={"max_summary_tokens": 63}).validate_startup()

    def test_knowledge_worker_and_retrieval_invariants(self) -> None:
        worker = KnowledgeWorkerSettings(
            _env_file=None,
            app_env="production",
            litellm_master_key="prod-litellm",
            knowledge_db_dsn="postgresql://knowledge_rw:Str0ngKnow99@db.prod.internal:5432/ops_flow",
            rabbitmq_url="amqps://ops_flow:Str0ngMq99@mq.prod.internal:5671/ops_flow",
        )
        validate_worker_settings(worker)

        with pytest.raises(RuntimeError, match="CHUNK_OVERLAP"):
            validate_worker_settings(
                KnowledgeWorkerSettings(_env_file=None, app_env="local", max_chunk_chars=100, chunk_overlap=100)
            )
        with pytest.raises(RuntimeError, match="EMBED_BATCH_SIZE"):
            validate_worker_settings(KnowledgeWorkerSettings(_env_file=None, app_env="local", embed_batch_size=64))
        with pytest.raises(RuntimeError, match="KNOWLEDGE_DB_DSN"):
            validate_worker_settings(
                worker.model_copy(
                    update={"knowledge_db_dsn": "postgresql://knowledge_rw:knowledge_rw_pass@postgres:5432/ops_flow"}
                )
            )
        with pytest.raises(RuntimeError, match="RABBITMQ_URL"):
            validate_worker_settings(
                worker.model_copy(update={"rabbitmq_url": "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow"})
            )

        retrieval = RetrievalSettings(
            _env_file=None,
            app_env="production",
            allow_eval_search_mode=False,
            internal_api_token="prod-internal",
            litellm_master_key="prod-litellm",
            knowledge_db_dsn="postgresql://knowledge_rw:Str0ngKnow99@db.prod.internal:5432/ops_flow",
        )
        validate_retrieval_settings(retrieval)

        with pytest.raises(RuntimeError, match="RERANK_TOP_K"):
            validate_retrieval_settings(RetrievalSettings(_env_file=None, app_env="local", rerank_top_k=30))
        with pytest.raises(RuntimeError, match="KNOWLEDGE_DB_DSN"):
            validate_retrieval_settings(
                retrieval.model_copy(
                    update={"knowledge_db_dsn": "postgresql://knowledge_rw:knowledge_rw_pass@postgres:5432/ops_flow"}
                )
            )

    def test_relay_and_migration_fail_closed(self) -> None:
        relay = RelaySettings(
            _env_file=None,
            app_env="production",
            ops_db_dsn="postgresql://ops_api_rw:Str0ngOps99@db.prod.internal:5432/ops_flow",
            rabbitmq_url="amqps://ops_flow:Str0ngMq99@mq.prod.internal:5671/ops_flow",
        )
        validate_relay_settings(relay)

        with pytest.raises(RuntimeError, match="BATCH_SIZE"):
            validate_relay_settings(RelaySettings(_env_file=None, app_env="local", batch_size=0))
        with pytest.raises(RuntimeError, match="BACKOFF_MIN_SEC"):
            validate_relay_settings(
                RelaySettings(_env_file=None, app_env="local", backoff_min_sec=10.0, backoff_max_sec=5.0)
            )
        with pytest.raises(RuntimeError, match="OPS_DB_DSN"):
            validate_relay_settings(
                relay.model_copy(update={"ops_db_dsn": "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow"})
            )
        with pytest.raises(RuntimeError, match="RABBITMQ_URL"):
            validate_relay_settings(
                relay.model_copy(update={"rabbitmq_url": "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow"})
            )

        mig_prod = _MigrationSettings(_env_file=None, app_env="production")
        with pytest.raises(RuntimeError, match="MIGRATION_DB_DSN"):
            validate_migration_dsn(mig_prod, "postgresql://postgres:postgres@postgres:5432/ops_flow")
        validate_migration_dsn(mig_prod, "postgresql://postgres:Str0ngSuper99@db.prod.internal:5432/ops_flow")

    @pytest.mark.skipif(not MCP_PYTHON.exists(), reason="mcp_server/.venv is not installed")
    def test_mcp_server_isolated_fail_closed_validation(self) -> None:
        def _run_probe(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("APP_ENV", "MCP_API_TOKEN", "MCP_READONLY_DB_DSN", "WEBHOOK_CHANNELS_JSON")
            }
            env.update(extra_env)
            return subprocess.run(
                [
                    str(MCP_PYTHON),
                    "-c",
                    "from mcp_server.server import McpServerSettings, validate_mcp_settings; "
                    "validate_mcp_settings(McpServerSettings(_env_file=None))",
                ],
                cwd=str(ROOT_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        # Typo APP_ENV=prod fails closed
        assert _run_probe({"APP_ENV": "prod"}).returncode != 0

        # Valid production settings pass
        valid_env = {
            "APP_ENV": "production",
            "MCP_API_TOKEN": "prod-strong-mcp-token",
            "MCP_READONLY_DB_DSN": "postgresql://mcp_readonly:Str0ngMcp99@db.prod.internal:5432/ops_flow",
            "WEBHOOK_CHANNELS_JSON": '{"ops_alert":"https://hooks.example.com/ops"}',
        }
        ok = _run_probe(valid_env)
        assert ok.returncode == 0, ok.stderr

        # Default password rejected in production
        assert (
            _run_probe(
                {**valid_env, "MCP_READONLY_DB_DSN": "postgresql://mcp_readonly:mcp_ro_pass@postgres:5432/ops_flow"}
            ).returncode
            != 0
        )
        # Blank webhook URL (mock mode) rejected in production
        assert _run_probe({**valid_env, "WEBHOOK_CHANNELS_JSON": '{"ops_alert":""}'}).returncode != 0
        # Plaintext http:// webhook rejected in production
        assert (
            _run_probe(
                {**valid_env, "WEBHOOK_CHANNELS_JSON": '{"ops_alert":"http://hooks.example.com/ops"}'}
            ).returncode
            != 0
        )
        # Malformed webhook URL rejected even in local
        assert _run_probe({"APP_ENV": "local", "WEBHOOK_CHANNELS_JSON": '{"ops_alert":"ftp://bad"}'}).returncode != 0


class TestPhase1RuntimeFixesAndComposeSafety:
    def test_today_kst_uses_utc_plus_9_boundary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 2026-05-01 16:00 UTC == 2026-05-02 01:00 KST
        fake_now = datetime(2026, 5, 1, 16, 0, 0, tzinfo=UTC).astimezone(shared_config.KST)
        monkeypatch.setattr(shared_config, "now_kst", lambda: fake_now)
        assert shared_config.today_kst() == date(2026, 5, 2)

    async def test_mcp_client_empty_tools_respects_cooldown_and_recovers(self) -> None:
        calls = 0

        class _FakeInnerClient:
            async def get_tools(self) -> list[Any]:
                nonlocal calls
                calls += 1
                return []

        client = McpClient(
            server_url="http://mcp-server:8001/mcp",
            api_token="dev-mcp-secret",
            enabled=True,
            empty_tools_retry_sec=60.0,
        )
        client._client = _FakeInnerClient()  # type: ignore[assignment]

        assert await client.get_tools() == []
        assert calls == 1
        # Immediate second call stays cached without hitting MCP server again
        assert await client.get_tools() == []
        assert calls == 1

        # After cooldown elapses, it retries discovery
        assert client._last_empty_loaded_monotonic is not None
        client._last_empty_loaded_monotonic -= 61.0
        assert await client.get_tools() == []
        assert calls == 2

    def test_retrieval_client_separates_sync_status_and_search_timeouts(self) -> None:
        client = RetrievalClient(
            base_url="http://retrieval-service:8002",
            internal_api_token="dev-internal-token",
        )
        assert client._timeout.read == 16.0
        assert client._sync_status_timeout.read == 5.0

    def test_compose_security_defaults_and_dockerignore(self) -> None:
        compose_raw = (ROOT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        # No hardcoded un-interpolated local passwords inside DSN defaults
        for raw_literal in (
            ":ops_rw_pass@",
            ":knowledge_rw_pass@",
            ":mcp_ro_pass@",
            ":ops_flow_pass@",
            ":postgres@",
        ):
            assert raw_literal not in compose_raw, f"Un-interpolated password literal found: {raw_literal}"

        compose = yaml.safe_load(compose_raw)
        services = compose["services"]
        assert services["api"]["ports"] == ["${API_BIND_ADDR:-127.0.0.1}:${API_HOST_PORT:-8000}:8000"]
        assert (
            services["retrieval-service"]["environment"]["ALLOW_EVAL_SEARCH_MODE"] == "${ALLOW_EVAL_SEARCH_MODE:-false}"
        )
        assert services["retrieval-service"]["stop_grace_period"] == "20s"
        assert services["rag-worker"]["stop_grace_period"] == "40s"
        assert "APP_ENV" in services["migration"]["environment"]
        assert "APP_ENV" in services["postgres"]["environment"]

        mcp_dockerignore = (ROOT_DIR / "mcp_server" / ".dockerignore").read_text(encoding="utf-8").splitlines()
        assert ".env" in mcp_dockerignore


class TestPhase2TuningAndSafetyGuards:
    def test_pool_size_and_llm_timeout_bounds_and_pg_matrix_budget(self) -> None:
        ops = OpsSettings(_env_file=None, app_env="local")
        worker = KnowledgeWorkerSettings(_env_file=None, app_env="local")
        retrieval = RetrievalSettings(_env_file=None, app_env="local")
        relay = RelaySettings(_env_file=None, app_env="local")

        # Default 1x / 2x-api / all-2x connection matrix stays well below PG max_connections=100 (97 usable)
        mcp_max = 2 + 2
        api_max = ops.ops_db_pool_size + ops.ops_db_max_overflow + ops.langgraph_pool_max_size
        worker_max = worker.knowledge_db_pool_size + worker.knowledge_db_max_overflow
        retrieval_max = retrieval.knowledge_pool_max_size
        relay_max = relay.relay_db_pool_size + relay.relay_db_max_overflow

        total_1x = api_max + worker_max + retrieval_max + relay_max + mcp_max
        assert total_1x == 30
        assert total_1x + api_max == 44
        assert total_1x * 2 == 60 < 97

        with pytest.raises(RuntimeError, match="OPS_DB_POOL_SIZE"):
            ops.model_copy(update={"ops_db_pool_size": 0}).validate_startup()
        with pytest.raises(RuntimeError, match="OPS_DB_MAX_OVERFLOW"):
            ops.model_copy(update={"ops_db_max_overflow": -1}).validate_startup()
        with pytest.raises(RuntimeError, match="LANGGRAPH_POOL_MAX_SIZE"):
            ops.model_copy(update={"langgraph_pool_max_size": 0}).validate_startup()
        with pytest.raises(RuntimeError, match="LLM_READ_TIMEOUT_SEC"):
            ops.model_copy(update={"llm_read_timeout_sec": 0.0}).validate_startup()
        with pytest.raises(RuntimeError, match="KNOWLEDGE_DB_POOL_SIZE"):
            worker.model_copy(update={"knowledge_db_pool_size": 0}).validate_startup()
        with pytest.raises(RuntimeError, match="KNOWLEDGE_POOL_MAX_SIZE"):
            retrieval.model_copy(update={"knowledge_pool_max_size": 0}).validate_startup()
        with pytest.raises(RuntimeError, match="RELAY_DB_POOL_SIZE"):
            relay.model_copy(update={"relay_db_pool_size": 0}).validate_startup()

    async def test_model_router_wires_llm_read_timeout_sec(self) -> None:
        settings = OpsSettings(
            _env_file=None,
            app_env="local",
            litellm_llm_base_url="http://litellm:4000/v1",
            litellm_master_key="dev-litellm-master-key",
            llm_read_timeout_sec=62.5,
        )
        router = ModelRouter(settings)
        try:
            model = router.get_main_model()
            assert router._get_http_client().timeout.read == 62.5
            assert model.request_timeout == 62.5
        finally:
            await router.aclose()

    def test_compute_recursion_limit_scales_with_max_iterations(self) -> None:
        assert compute_recursion_limit(1) == 25
        assert compute_recursion_limit(3) == 25
        assert compute_recursion_limit(5) == 30
        assert compute_recursion_limit(10) == 50

    async def test_list_chat_history_preserves_newest_messages_in_asc_order(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from types import SimpleNamespace

        executed_sql: list[str] = []
        # Simulated DB rows returned in DESC order (newest first)
        row_new = SimpleNamespace(
            turn_id="turn-2",
            role="assistant",
            content="newest",
            route="ops_query",
            trace_id="b" * 32,
            sources_json=[],
            latency_ms=100,
            created_at=datetime(2026, 5, 1, 10, 1, tzinfo=UTC),
        )
        row_old = SimpleNamespace(
            turn_id="turn-1",
            role="user",
            content="older",
            route="ops_query",
            trace_id="a" * 32,
            sources_json=[],
            latency_ms=None,
            created_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        )

        class _FakeScalars:
            def all(self) -> list[Any]:
                return [row_new, row_old]

        class _FakeResult:
            def scalars(self) -> _FakeScalars:
                return _FakeScalars()

        class _FakeSession:
            async def execute(self, stmt: Any) -> _FakeResult:
                executed_sql.append(str(stmt))
                return _FakeResult()

        with caplog.at_level("WARNING"):
            items = await list_chat_history(_FakeSession(), "thread-1", limit=2)  # type: ignore[arg-type]

        assert len(executed_sql) == 1
        assert "DESC" in executed_sql[0]
        assert "LIMIT" in executed_sql[0]
        assert [i.content for i in items] == ["older", "newest"]
        assert any("안전 상한" in rec.message for rec in caplog.records)

    async def test_list_active_policies_applies_limit_and_warns_at_cap(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from types import SimpleNamespace

        executed_sql: list[str] = []
        policy_row = SimpleNamespace(
            id=1,
            doc_code="POL-001",
            title="Test Policy",
            version=1,
            content_md="# Body",
            effective_date=date(2026, 1, 1),
            is_active=True,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

        class _FakeScalars:
            def all(self) -> list[Any]:
                return [policy_row]

        class _FakeResult:
            def scalars(self) -> _FakeScalars:
                return _FakeScalars()

        class _FakeSession:
            async def execute(self, stmt: Any) -> _FakeResult:
                executed_sql.append(str(stmt))
                return _FakeResult()

        with caplog.at_level("WARNING"):
            policies = await list_active_policies(_FakeSession(), limit=1)  # type: ignore[arg-type]

        assert len(executed_sql) == 1
        assert "LIMIT" in executed_sql[0]
        assert len(policies) == 1
        assert any("안전 상한" in rec.message for rec in caplog.records)


class TestPhase3DomainPolicySSOT:
    def test_prompts_profile_slots_and_tool_names_stay_in_sync(self) -> None:
        from app.ops.agent.prompts import (
            ALLOWED_PROFILE_SLOTS,
            MAX_PROFILE_SLOTS,
            PROFILE_EXTRACTION_SYSTEM_PROMPT,
            PROFILE_SLOT_SPECS,
            ProfileSlotItem,
            build_ops_system_prompt,
        )
        from app.ops.agent.tools import (
            NO_RELEVANT_DOCUMENTS_SIGNAL,
            RAG_SERVICE_UNAVAILABLE_SIGNAL,
            SEARCH_TOOL_NAME,
            SEND_WEBHOOK_TOOL_NAME,
        )

        # MAX_PROFILE_SLOTS remains 20 for legacy Store compatibility
        assert MAX_PROFILE_SLOTS == 20
        assert ALLOWED_PROFILE_SLOTS == tuple(PROFILE_SLOT_SPECS.keys())
        key_desc = ProfileSlotItem.model_fields["key"].description or ""
        for slot_key in ALLOWED_PROFILE_SLOTS:
            assert slot_key in key_desc
            assert f"- {slot_key}:" in PROFILE_EXTRACTION_SYSTEM_PROMPT

        ops_prompt = build_ops_system_prompt()
        for token in (
            SEARCH_TOOL_NAME,
            SEND_WEBHOOK_TOOL_NAME,
            RAG_SERVICE_UNAVAILABLE_SIGNAL,
            NO_RELEVANT_DOCUMENTS_SIGNAL,
        ):
            assert token in ops_prompt

    @pytest.mark.skipif(not MCP_PYTHON.exists(), reason="mcp_server/.venv is not installed")
    def test_mcp_dynamic_webhook_enum_and_holiday_fallback_behavior(self, tmp_path: Path) -> None:
        custom_holidays = tmp_path / "custom_holidays.json"
        custom_holidays.write_text(
            '{"2028": [{"date": "2028-01-01", "name": "신정"}]}',
            encoding="utf-8",
        )
        script = f"""
import asyncio, json
from pathlib import Path
import httpx
from mcp_server.server import McpServerSettings, create_mcp_server, validate_mcp_settings
from mcp_server.tools.external_tools import get_kr_holidays_and_workdays_impl

# 1. Dynamic webhook channel enum & custom holidays path reflected in FastMCP tool schema
settings = McpServerSettings(
    _env_file=None,
    webhook_channels_json='{{"billing":"","security_ops":""}}',
    local_holidays_path={str(custom_holidays)!r},
)
mcp = create_mcp_server(settings)
tools = {{t.name: t for t in asyncio.run(mcp.list_tools())}}
wh = tools["send_team_webhook"]
assert wh.parameters["properties"]["channel_key"]["enum"] == ["billing", "security_ops"], wh.parameters
assert "billing" in (wh.description or "") and "security_ops" in (wh.description or "")
hol = tools["get_kr_holidays_and_workdays"]
assert "2028" in (hol.description or ""), hol.description

# 2. Missing local_holidays_path fails closed at startup
bad_settings = McpServerSettings(_env_file=None, local_holidays_path={str(tmp_path / "missing.json")!r})
try:
    validate_mcp_settings(bad_settings)
    raise AssertionError("Expected RuntimeError for missing local_holidays_path")
except RuntimeError as exc:
    assert "LOCAL_HOLIDAYS_PATH" in str(exc)

# 3. Nager API success for 2029 (outside local 2025-2027) must NOT emit a false-positive local warning
async def _check_holidays():
    ok_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=[{{"date": "2029-01-01", "localName": "신정"}}])
    )
    async with httpx.AsyncClient(transport=ok_transport) as client:
        res_ok = await get_kr_holidays_and_workdays_impl(
            start_date="2029-01-01",
            end_date="2029-01-02",
            http_client=client,
        )
    assert res_ok["source"] == "nager_api"
    assert res_ok["warning"] is None, res_ok

    # 4. Nager API failure for 2029 falls back and emits dynamic range warning
    def _fail(_req):
        raise httpx.ConnectTimeout("timeout")

    fail_transport = httpx.MockTransport(_fail)
    async with httpx.AsyncClient(transport=fail_transport) as client:
        res_fb = await get_kr_holidays_and_workdays_impl(
            start_date="2029-01-01",
            end_date="2029-01-02",
            http_client=client,
        )
    assert res_fb["source"] == "local_fallback"
    assert res_fb["warning"] is not None
    assert "2025-2027" in res_fb["warning"] and "2029" in res_fb["warning"]

    # 5. Custom local holidays file covering 2028 has no warning on fallback for 2028
    async with httpx.AsyncClient(transport=fail_transport) as client:
        res_custom = await get_kr_holidays_and_workdays_impl(
            start_date="2028-01-01",
            end_date="2028-01-03",
            local_holidays_path=Path({str(custom_holidays)!r}),
            http_client=client,
        )
    assert res_custom["source"] == "local_fallback"
    assert res_custom["warning"] is None, res_custom
    assert any(h["date"] == "2028-01-01" for h in res_custom["holidays"])

asyncio.run(_check_holidays())
"""
        probe = subprocess.run(
            [str(MCP_PYTHON), "-c", script],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0, f"STDOUT:\n{probe.stdout}\nSTDERR:\n{probe.stderr}"


class TestPhase4LightweightContracts:
    def test_app_version_matches_pyproject_toml(self) -> None:
        from app.shared.version import APP_VERSION, APP_VERSION_SHORT

        pyproject = tomllib.loads((ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))
        assert APP_VERSION == pyproject["project"]["version"]
        major_minor = ".".join(APP_VERSION.split(".")[:2])
        assert APP_VERSION_SHORT == f"v{major_minor}"

    @pytest.mark.skipif(not MCP_PYTHON.exists(), reason="mcp_server/.venv is not installed")
    def test_board_categories_match_between_ops_and_isolated_mcp_server(self) -> None:
        from app.ops.domain.schemas import PostCategory

        ops_categories = sorted(get_args(PostCategory))
        probe = subprocess.run(
            [
                str(MCP_PYTHON),
                "-c",
                "import json; from mcp_server.tools.rdb_tools import ALLOWED_BOARD_CATEGORIES; "
                "print(json.dumps(sorted(ALLOWED_BOARD_CATEGORIES)))",
            ],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0, probe.stderr
        import json

        assert json.loads(probe.stdout) == ops_categories

    def test_frontend_prometheus_metric_names_match_metrics_registry(self) -> None:
        from app.ops.metrics import MetricsRegistry

        registry = MetricsRegistry()
        # Trigger sample creation for labeled metrics so generate_latest emits all families
        registry.active_sse_connections.set(0)
        registry.http_requests_total.labels(method="GET", path="/health", status="200").inc()
        registry.http_request_duration_seconds.labels(method="GET", path="/health").observe(0.01)
        registry.sse_stream_duration_seconds.labels(path="/api/v1/chat/stream").observe(0.1)
        registry.sse_ttft_seconds.labels(path="/api/v1/chat/stream").observe(0.05)
        registry.rag_unavailable_total.inc(0)
        registry.db_pool_exhausted_total.inc(0)
        registry.lock_lost_total.inc(0)
        registry.lock_backend_unavailable_total.inc(0)

        rendered = registry.render()[0].decode("utf-8")
        exposed_series = set(re.findall(r"^(api_[a-z0-9_]+)(?:\{|\s)", rendered, flags=re.MULTILINE))

        static_dir = ROOT_DIR / "app" / "static"
        static_files = sorted(p for p in static_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".html", ".js"})
        assert static_files, "Expected frontend .html/.js files under app/static"

        referenced: set[str] = set()
        forbidden_dom_sinks = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write")
        for file_path in static_files:
            content = file_path.read_text(encoding="utf-8")
            referenced.update(re.findall(r"""['"](api_[a-z0-9_]+)['"]""", content))

            # Confirm hardcoded EMP-001 fallback is absent across all static HTML/JS files
            assert "EMP-001" not in content, f"Hardcoded EMP-001 found in {file_path}"

            # Enforce zero-innerHTML XSS hygiene across all static HTML/JS files
            for sink in forbidden_dom_sinks:
                assert sink not in content, f"Forbidden DOM sink '{sink}' found in {file_path}"

        assert referenced, "Expected app/static/**/*.{html,js} to reference api_* Prometheus metrics"
        missing = referenced - exposed_series
        assert not missing, f"Frontend references unknown Prometheus metrics: {sorted(missing)}"

    def test_compose_non_docker_env_vars_are_declared_in_env_example(self) -> None:
        compose_raw = (ROOT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        env_example_raw = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")

        referenced_vars = set(re.findall(r"\$\{([A-Z0-9_]+)", compose_raw))
        declared_vars = set(re.findall(r"^#?\s*([A-Z0-9_]+)=", env_example_raw, flags=re.MULTILINE))
        optional_container_only = {"RELAY_HEARTBEAT_PATH", "WORKER_HEARTBEAT_PATH"}
        non_docker_vars = {
            v for v in referenced_vars if not v.startswith("DOCKER_") and v not in optional_container_only
        }
        missing = non_docker_vars - declared_vars
        assert not missing, f"docker-compose.yml references vars missing from .env.example: {sorted(missing)}"

    def test_phase4_script_fixes_and_dynamic_payload_error_kib(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.shared.events import EventPayloadTooLargeError
        from scripts import prepare_infinity_onnx, seed_data, smoke_litellm

        assert prepare_infinity_onnx.DEFAULT_OUTPUT_DIR.is_absolute()
        assert prepare_infinity_onnx.DEFAULT_OUTPUT_DIR == ROOT_DIR / ".cache" / "infinity_onnx"

        monkeypatch.setenv("OMP_NUM_THREADS", "6")
        assert prepare_infinity_onnx._default_omp_threads() == 6

        monkeypatch.setenv("API_HOST_PORT", "8123")
        assert seed_data.resolve_default_api_url() == "http://localhost:8123"

        monkeypatch.delenv("LITELLM_LLM_BASE_URL", raising=False)
        monkeypatch.delenv("LITELLM_HOST_PORT", raising=False)
        monkeypatch.setattr(
            smoke_litellm,
            "_SmokeHostSettings",
            lambda: type("_Stub", (), {"litellm_host_port": 4099})(),
        )
        assert smoke_litellm._resolve_cli_base_url(None) == "http://localhost:4099/v1"

        err_default = EventPayloadTooLargeError(204_801)
        assert "(200 KiB)" in str(err_default)
        err_custom = EventPayloadTooLargeError(150_000, max_bytes=102_400)
        assert "(100 KiB)" in str(err_custom)
