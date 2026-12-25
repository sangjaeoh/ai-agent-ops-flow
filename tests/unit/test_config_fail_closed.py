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
    BaseServiceSettings,
    validate_production_dsn,
    validate_production_redis_url,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
MCP_PYTHON = ROOT_DIR / "backend" / "ops" / "mcp" / ".venv" / "bin" / "python"


class TestAppEnvAndDsnValidation:
    def test_app_env_and_dsn_redis_validation(self) -> None:
        assert BaseServiceSettings(_env_file=None, app_env="  PRODUCTION ").is_production is True
        assert BaseServiceSettings(_env_file=None, app_env=" Local ").is_production is False
        for bad_env in ("prod", "staging", "dev", ""):
            with pytest.raises(ValidationError):
                BaseServiceSettings(_env_file=None, app_env=bad_env)

        secret_like = "dev-super-secret-leak-check"
        for bad_url in (
            "",
            "not-a-url",
            "postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow",
            f"postgresql://ops_api_rw:{secret_like}@postgres:5432/ops_flow",
        ):
            with pytest.raises(RuntimeError) as exc_info:
                validate_production_dsn("OPS_DB_DSN", bad_url, allowed_schemes=("postgresql", "postgres"))
            assert secret_like not in str(exc_info.value)
        validate_production_dsn(
            "OPS_DB_DSN",
            "postgresql://ops_api_rw:Str0ng%40Pass%3A99@db.prod.internal:5432/ops_flow",
            allowed_schemes=("postgresql", "postgres"),
        )

        for bad_redis in ("", "redis://redis:6379/0", "redis://redis:6379/1", "redis://:dev-redis-pass@redis:6379/0"):
            with pytest.raises(RuntimeError, match="REDIS_LOCK_URL"):
                validate_production_redis_url("REDIS_LOCK_URL", bad_redis)
        validate_production_redis_url("REDIS_LOCK_URL", "rediss://:Str0ngRedis99@cache.prod.internal:6379/0")


class TestServiceFailClosedMatrix:
    def test_ops_settings_slimmed_fields_and_startup_bounds(self) -> None:
        base = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        assert base.llm_chat_alias == "ops-chat"
        assert base.chat_history_window_turns == 8
        assert base.lock_ttl_ms == 120_000
        for removed in (
            "llm_fast_alias",
            "llm_main_alias",
            "compression_enabled",
            "prune_trigger_messages",
            "prune_keep_messages",
            "simple_prune_threshold",
            "max_summary_tokens",
            "lock_heartbeat_interval_sec",
            "lock_safety_margin_sec",
            "bg_drain_timeout_sec",
        ):
            assert removed not in OpsSettings.model_fields
        base.validate_startup()

        for field, val, pattern in (
            ("chat_history_window_turns", 0, "CHAT_HISTORY_WINDOW_TURNS"),
            ("lock_ttl_ms", 0, "LOCK_TTL_MS"),
            ("sse_drain_timeout_sec", 73, "Total shutdown budget"),
            ("max_iterations", 11, "MAX_ITERATIONS"),
            ("litellm_llm_base_url", "ftp://bad", "LITELLM_LLM_BASE_URL"),
            ("retrieval_service_url", "", "RETRIEVAL_SERVICE_URL"),
            ("retrieval_read_timeout_sec", float("nan"), "RETRIEVAL_READ_TIMEOUT_SEC"),
            ("mcp_retry_cooldown_sec", -0.1, "MCP_RETRY_COOLDOWN_SEC"),
        ):
            with pytest.raises(RuntimeError, match=pattern):
                base.model_copy(update={field: val}).validate_startup()

        with pytest.raises(RuntimeError, match="MCP_SERVER_URL"):
            base.model_copy(update={"mcp_enabled": True, "mcp_server_url": "bad-url"}).validate_startup()
        with pytest.raises(RuntimeError, match="LANGFUSE_BASE_URL"):
            base.model_copy(
                update={"langfuse_public_key": "pk-test", "langfuse_base_url": "bad-url"}
            ).validate_startup()

        prod = OpsSettings(
            _env_file=None,
            app_env="production",
            default_user_id="",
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

    def test_worker_retrieval_relay_migration_and_mcp_fail_closed(self) -> None:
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

        relay = RelaySettings(
            _env_file=None,
            app_env="production",
            ops_db_dsn="postgresql://ops_api_rw:Str0ngOps99@db.prod.internal:5432/ops_flow",
            rabbitmq_url="amqps://ops_flow:Str0ngMq99@mq.prod.internal:5671/ops_flow",
        )
        validate_relay_settings(relay)
        for relay_field, relay_val, relay_pattern in (
            ("batch_size", 0, "BATCH_SIZE"),
            ("poll_interval_sec", float("nan"), "POLL_INTERVAL_SEC"),
            ("poll_interval_sec", 0.0, "POLL_INTERVAL_SEC"),
            ("backoff_min_sec", -1.0, "BACKOFF_MIN_SEC"),
            ("backoff_max_sec", float("inf"), "BACKOFF_MAX_SEC"),
        ):
            with pytest.raises(RuntimeError, match=relay_pattern):
                validate_relay_settings(RelaySettings(_env_file=None, app_env="local", **{relay_field: relay_val}))
        with pytest.raises(RuntimeError, match="BACKOFF_MIN_SEC"):
            validate_relay_settings(
                RelaySettings(_env_file=None, app_env="local", backoff_min_sec=5.0, backoff_max_sec=2.0)
            )

        mig_prod = _MigrationSettings(_env_file=None, app_env="production")
        with pytest.raises(RuntimeError, match="MIGRATION_DB_DSN"):
            validate_migration_dsn(mig_prod, "postgresql://postgres:postgres@postgres:5432/ops_flow")

        assert MCP_PYTHON.exists(), f"Expected independent ops-mcp venv at {MCP_PYTHON}. Run 'make setup' first."
        res = subprocess.run(
            [
                str(MCP_PYTHON),
                "-c",
                "from ops_mcp.core.config import McpServerSettings, validate_mcp_settings; validate_mcp_settings(McpServerSettings(_env_file=None))",
            ],
            cwd=str(ROOT_DIR),
            env={**os.environ, "APP_ENV": "prod"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0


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

        client = RetrievalClient(base_url="http://retrieval-service:8002", internal_api_token="tok")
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
        assert "api-2" not in services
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

        # Keep EMP-001 hardcoded check and zero-XSS sink hygiene check across frontend/web/src/**/*.{ts,tsx}
        web_src_dir = ROOT_DIR / "frontend" / "web" / "src"
        web_files = sorted(p for p in web_src_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".ts", ".tsx"})
        assert web_files
        assert not (ROOT_DIR / "app").exists()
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
