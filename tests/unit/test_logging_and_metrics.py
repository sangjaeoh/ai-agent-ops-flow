from __future__ import annotations

import io
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import AIMessageChunk

from ops_api.core.auth import get_current_user
from ops_api.core.metrics import (
    HTTP_REQUEST_DURATION_BUCKETS,
    SSE_STREAM_DURATION_BUCKETS,
    SSE_TTFT_BUCKETS,
    MetricsRegistry,
)
from ops_api.domain.identity import ActorRole, CurrentUser, EmploymentStatus
from ops_api.infra.llm import ModelRouter
from ops_api.main import create_app
from ops_api.server import create_server
from ops_common.config import OpsSettings
from shared.contracts.ids import new_uuidv7
from shared.http.middleware import (
    DEFAULT_CSP_POLICY,
    SecurityHeadersMiddleware,
    TraceIdMiddleware,
    resolve_trace_id,
)
from shared.runtime.logging import (
    REDACTED_VALUE,
    build_log_formatter,
    configure_logging,
    mask_dsn_credentials,
    thread_id_var,
    trace_id_var,
)
from tests.helpers import FakeStreamingChatModel

_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
ROOT_DIR = Path(__file__).resolve().parents[2]
MCP_PYTHON = ROOT_DIR / "backend" / "ops" / "mcp" / ".venv" / "bin" / "python"


class TestStructlogLoggingContract:
    def test_json_format_masks_secrets_dsns_and_preserves_allowlisted_keys(self) -> None:
        formatter = build_log_formatter("api", log_format="json", app_env="local")
        trace_tok = trace_id_var.set("a" * 32)
        thread_tok = thread_id_var.set("thread-42")
        try:
            try:
                raise RuntimeError("postgresql://postgres:verysecret@db:5432/ops_flow")
            except RuntimeError:
                exc_info = sys.exc_info()
            record = logging.LogRecord(
                name="app.ops.test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="Connecting to %s",
                args=("postgresql://ops_api_rw:super_secret_pw@postgres:5432/ops_flow",),
                exc_info=exc_info,
            )
            record.event = "db_connect_attempt"
            record.authorization = "Bearer top-secret"
            record.litellm_master_key = "sk-master"
            record.lock_token = "lock-uuid-keep-visible"
            record.output_tokens = 28
            record.nested = {
                "api_key": "nested-bare-api-key",
                "X-Internal-Token": "nested-header-token",
                "dsn": "amqp://ops_flow:ops_flow_pass@rabbitmq:5672/ops_flow",
            }
            line = formatter.format(record)
            parsed = json.loads(line)

            assert parsed["service"] == "api"
            assert parsed["trace_id"] == "a" * 32
            assert parsed["thread_id"] == "thread-42"
            assert parsed["message"] == "Connecting to postgresql://[REDACTED]@postgres:5432/ops_flow"
            assert parsed["authorization"] == REDACTED_VALUE
            assert parsed["litellm_master_key"] == REDACTED_VALUE
            assert parsed["nested"]["api_key"] == REDACTED_VALUE
            assert parsed["nested"]["X-Internal-Token"] == REDACTED_VALUE
            assert parsed["nested"]["dsn"] == "amqp://[REDACTED]@rabbitmq:5672/ops_flow"
            assert "verysecret" not in parsed["exception"]
            assert parsed["lock_token"] == "lock-uuid-keep-visible"
            assert parsed["output_tokens"] == 28
        finally:
            trace_id_var.reset(trace_tok)
            thread_id_var.reset(thread_tok)

    def test_production_json_dsn_masking_and_uvicorn_access_propagation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        prod_fmt = build_log_formatter("api", log_format="console", app_env="production")
        rec = logging.LogRecord("app", logging.INFO, __file__, 1, "booted", (), None)
        assert json.loads(prod_fmt.format(rec))["event"] == "booted"

        assert mask_dsn_credentials("redis://:secret@redis:6379/0") == "redis://[REDACTED]@redis:6379/0"
        assert mask_dsn_credentials("rediss://:secret@redis.prod:6379/0") == "rediss://[REDACTED]@redis.prod:6379/0"
        assert mask_dsn_credentials("redis://redis:6379/0") == "redis://redis:6379/0"

        buf = io.StringIO()
        monkeypatch.setattr("sys.stdout", buf)
        configure_logging("api", "INFO", log_format="json", app_env="local")
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/health", "1.1", 200)
        parsed = json.loads(buf.getvalue().splitlines()[-1])
        assert parsed["logger"] == "uvicorn.access" and parsed["service"] == "api"
        assert create_server(fastapi_app=FastAPI(), settings=OpsSettings(_env_file=None)).config.log_config is None


class TestTraceIdMiddlewareSecurityHeadersAndEightMetrics:
    async def test_trace_id_security_headers_and_metrics_eight_families(self) -> None:
        assert resolve_trace_id("ABCDEF0123456789ABCDEF0123456789") == "abcdef0123456789abcdef0123456789"
        assert _HEX_32_RE.fullmatch(resolve_trace_id("invalid")) is not None

        recorded: list[tuple[str, int]] = []
        app = FastAPI()
        app.add_middleware(SecurityHeadersMiddleware)
        app.add_middleware(
            TraceIdMiddleware, on_request_complete=lambda s, c, _d, _ct: recorded.append((str(s.get("path")), c))
        )

        @app.get("/ping")
        async def ping() -> JSONResponse:
            return JSONResponse({"trace_id": trace_id_var.get()})

        @app.get("/docs")
        async def docs() -> JSONResponse:
            return JSONResponse({"docs": True})

        @app.get("/stream")
        async def stream() -> StreamingResponse:
            return StreamingResponse(iter(["data: ok\n\n"]), media_type="text/event-stream")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get("/ping", headers={"X-Trace-Id": "bad"})
            assert _HEX_32_RE.fullmatch(r1.headers["x-trace-id"])
            assert r1.headers["content-security-policy"] == DEFAULT_CSP_POLICY
            assert "content-security-policy" not in (await client.get("/docs")).headers
            valid_hex = "0123456789abcdef0123456789abcdef"
            assert (await client.get("/stream", headers={"X-Trace-Id": valid_hex.upper()})).headers[
                "x-trace-id"
            ] == valid_hex
        assert recorded[0][0] == "/ping"

        # MetricsRegistry exposes exactly the 8 retained metrics (no api_lock_lost_total)
        reg = MetricsRegistry()
        assert not hasattr(reg, "lock_lost_total")
        reg.active_sse_connections.set(0)
        reg.http_requests_total.labels(method="GET", path="/health", status="200").inc()
        reg.rag_unavailable_total.inc(0)
        reg.db_pool_exhausted_total.inc(0)
        reg.lock_backend_unavailable_total.inc(0)
        reg.http_request_duration_seconds.labels(method="GET", path="/health").observe(0.02)
        reg.sse_stream_duration_seconds.labels(path="/api/v1/chat/stream").observe(1.0)
        reg.sse_ttft_seconds.labels(path="/api/v1/chat/stream").observe(0.2)
        text = reg.render()[0].decode("utf-8")
        assert "api_lock_lost_total" not in text
        for prefix in (
            "api_active_sse_connections",
            "api_http_requests_total",
            "api_rag_unavailable_total",
            "api_db_pool_exhausted_total",
            "api_lock_backend_unavailable_total",
            "api_http_request_duration_seconds_bucket",
            "api_sse_stream_duration_seconds_bucket",
            "api_sse_ttft_seconds_bucket",
        ):
            assert prefix in text
        for upper in (*HTTP_REQUEST_DURATION_BUCKETS, *SSE_STREAM_DURATION_BUCKETS, *SSE_TTFT_BUCKETS):
            assert f'le="{upper}"' in text

    async def test_api_rest_sse_ttft_histograms_isolated_and_exclude_metrics(self) -> None:
        chat_ok = FakeStreamingChatModel(chunks=[AIMessageChunk(content="안녕"), AIMessageChunk(content="하세요")])
        settings = OpsSettings(_env_file=None, app_env="local", langfuse_public_key="", langfuse_secret_key="")
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, chat_model=chat_ok),
            open_db_pool=False,
            open_redis=False,
        )
        test_user = CurrentUser(
            id=new_uuidv7(),
            user_key="EMP-001",
            display_name="김민수",
            actor_role=ActorRole.MEMBER,
            employee_id=new_uuidv7(),
            emp_code="EMP-001",
            employment_status=EmploymentStatus.ACTIVE,
        )
        app.dependency_overrides[get_current_user] = lambda: test_user
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/health")).status_code == 200
                assert (await client.post("/api/v1/chat/stream", json={"message": "   "})).status_code == 422
                assert (
                    await client.post("/api/v1/chat/stream", json={"thread_id": str(new_uuidv7()), "message": "안녕"})
                ).status_code == 200
                chat_ok.raise_on_call = RuntimeError("fail before token")
                assert (
                    await client.post("/api/v1/chat/stream", json={"thread_id": str(new_uuidv7()), "message": "실패"})
                ).status_code == 200
                m = (await client.get("/metrics")).text
                assert 'path="/metrics"' not in m
                assert "api_lock_lost_total" not in m
                assert 'api_sse_stream_duration_seconds_count{path="/api/v1/chat/stream"} 2.0' in m
                assert 'api_sse_ttft_seconds_count{path="/api/v1/chat/stream"} 1.0' in m


class TestMcpServerLoggingAndDbParity:
    def test_mcp_server_log_formatter_trace_id_and_db_parity(self) -> None:
        assert MCP_PYTHON.exists(), f"Expected independent ops-mcp venv at {MCP_PYTHON}. Run 'make setup' first."
        from shared.db import sqlalchemy as shared_sqlalchemy
        from shared.runtime import config as shared_config
        from shared.runtime import logging as shared_logging

        with patch.object(shared_sqlalchemy, "create_async_engine") as spy_shared:
            shared_sqlalchemy.create_async_pg_engine("postgresql://u:p@db:5432/ops", pool_size=2, max_overflow=2)
        shared_connect_args = spy_shared.call_args.kwargs["connect_args"]

        # Shared side behavioral masking parity on identical sensitive/allowlisted vector
        shared_fmt = build_log_formatter("ops-api", log_format="json", app_env="local")
        try:
            raise RuntimeError("redis://:exc_secret@redis:6379/0")
        except RuntimeError:
            parity_exc_info = sys.exc_info()

        rec = logging.LogRecord(
            name="parity.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="연결 %s",
            args=("postgresql://mcp_readonly:dsn_secret_pw@postgres:5432/ops_flow",),
            exc_info=parity_exc_info,
        )
        rec.event = "parity_check"
        rec.authorization = "Bearer top-secret"
        rec.mcp_api_token = "tok-secret"
        rec.client_secret = "cli-secret"
        rec.litellm_master_key = "sk-master"
        rec.lock_token = "lock-uuid-keep-visible"
        rec.output_tokens = 42
        rec.nested = {
            "api_key": "nested-api-key",
            "X-Internal-Token": "nested-token",
            "dsn": "amqp://ops_flow:amqp_secret@rabbitmq:5672/ops_flow",
        }
        shared_parsed = json.loads(shared_fmt.format(rec))

        default_passwords = sorted(shared_config.DEFAULT_LOCAL_DSN_PASSWORDS)
        pg_schemes = list(shared_config.PG_DSN_SCHEMES)
        probe = (
            "import json, logging, sys\n"
            "from unittest.mock import patch\n"
            "from ops_mcp.core import database as mcp_database\n"
            "from ops_mcp.core import logging as mcp_log_config\n"
            "from ops_mcp.core import runtime as mcp_runtime\n"
            "from ops_mcp.core.config import McpServerSettings, validate_mcp_settings\n"
            "from ops_mcp.core.logging import McpJsonFormatter, trace_id_var\n"
            "with patch.object(mcp_database, 'create_async_engine') as spy_mcp:\n"
            "    mcp_database.create_mcp_engine('postgresql://u:p@db:5432/ops', pool_size=2, max_overflow=2)\n"
            "mcp_connect_args = spy_mcp.call_args.kwargs['connect_args']\n"
            "try:\n"
            "    raise RuntimeError('redis://:exc_secret@redis:6379/0')\n"
            "except RuntimeError:\n"
            "    parity_exc = sys.exc_info()\n"
            "prec = logging.LogRecord('parity.test', logging.INFO, 'p.py', 1, '연결 %s', ('postgresql://mcp_readonly:dsn_secret_pw@postgres:5432/ops_flow',), parity_exc)\n"
            "prec.event = 'parity_check'; prec.authorization = 'Bearer top-secret'; prec.mcp_api_token = 'tok-secret'\n"
            "prec.client_secret = 'cli-secret'; prec.litellm_master_key = 'sk-master'; prec.lock_token = 'lock-uuid-keep-visible'\n"
            "prec.output_tokens = 42\n"
            "prec.nested = {'api_key': 'nested-api-key', 'X-Internal-Token': 'nested-token', 'dsn': 'amqp://ops_flow:amqp_secret@rabbitmq:5672/ops_flow'}\n"
            "mcp_parsed = json.loads(McpJsonFormatter('ops-mcp').format(prec))\n"
            "mcp_runtime.get_http_headers = lambda: {'x-trace-id': 'ABCDEF0123456789ABCDEF0123456789'}\n"
            "tid, tok = mcp_runtime.bind_request_trace_id()\n"
            "assert tid == 'abcdef0123456789abcdef0123456789'\n"
            "try:\n"
            "    raise RuntimeError('postgresql://u:boom_secret@db:5432/ops')\n"
            "except RuntimeError:\n"
            "    exc_info = sys.exc_info()\n"
            "rec = logging.LogRecord('ops_mcp.test', logging.INFO, 's.py', 1, 'ok %s', ('redis://:rpw@r:6379/0',), exc_info)\n"
            "rec.event = 'mcp_ok'; rec.mcp_api_token = 'secret'; rec.lock_token = 'keep'; rec.output_tokens = 9\n"
            "rec.nested = {'api_key': 'nested-secret', 'dsn': 'amqp://u:apw@mq:5672/vh'}\n"
            "out = json.loads(McpJsonFormatter('ops-mcp').format(rec))\n"
            "trace_id_var.reset(tok)\n"
            "assert out['trace_id'] == tid and out['mcp_api_token'] == '[REDACTED]'\n"
            "assert out['nested']['api_key'] == '[REDACTED]' and 'apw' not in out['nested']['dsn']\n"
            "assert 'rpw' not in out['message'] and 'boom_secret' not in out['exception']\n"
            "assert out['lock_token'] == 'keep' and out['output_tokens'] == 9\n"
            f"for weak_pw in {default_passwords!r}:\n"
            "    bad = McpServerSettings(\n"
            "        _env_file=None, app_env='production', mcp_api_token='prod-mcp-tok',\n"
            '        webhook_channels_json=\'{"ops_alert":"https://hooks.prod.internal/a"}\',\n'
            "        mcp_readonly_db_dsn=f'postgresql://mcp_readonly:{weak_pw}@db.prod.internal:5432/ops_flow',\n"
            "    )\n"
            "    try:\n"
            "        validate_mcp_settings(bad)\n"
            "        raise AssertionError(f'weak password accepted: {weak_pw}')\n"
            "    except RuntimeError:\n"
            "        pass\n"
            f"for scheme in {pg_schemes!r}:\n"
            "    good = McpServerSettings(\n"
            "        _env_file=None, app_env='production', mcp_api_token='prod-mcp-tok',\n"
            '        webhook_channels_json=\'{"ops_alert":"https://hooks.prod.internal/a"}\',\n'
            "        mcp_readonly_db_dsn=f'{scheme}://mcp_readonly:Str0ngMcp99@db.prod.internal:5432/ops_flow',\n"
            "    )\n"
            "    validate_mcp_settings(good)\n"
            "print(json.dumps({\n"
            "    'redacted_value': mcp_log_config.REDACTED_VALUE,\n"
            "    'sensitive_keys': sorted(mcp_log_config._SENSITIVE_EXACT_KEYS),\n"
            "    'pool_timeout': mcp_database.DEFAULT_POOL_TIMEOUT_SEC,\n"
            "    'pool_recycle': mcp_database.DEFAULT_POOL_RECYCLE_SEC,\n"
            "    'query_cache_size': mcp_database.DEFAULT_QUERY_CACHE_SIZE,\n"
            "    'connect_timeout': mcp_database.DEFAULT_CONNECT_TIMEOUT_SEC,\n"
            "    'connect_args': mcp_connect_args,\n"
            "    'mcp_parsed': mcp_parsed,\n"
            "}))\n"
        )
        proc = subprocess.run([str(MCP_PYTHON), "-c", probe], cwd=ROOT_DIR, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        mcp_data = json.loads(proc.stdout.strip().splitlines()[-1])

        assert mcp_data["redacted_value"] == shared_logging.REDACTED_VALUE
        assert set(mcp_data["sensitive_keys"]) == shared_logging._SENSITIVE_EXACT_KEYS
        assert mcp_data["pool_timeout"] == shared_sqlalchemy.DEFAULT_POOL_TIMEOUT_SEC
        assert mcp_data["pool_recycle"] == shared_sqlalchemy.DEFAULT_POOL_RECYCLE_SEC
        assert mcp_data["query_cache_size"] == shared_sqlalchemy.DEFAULT_QUERY_CACHE_SIZE
        assert mcp_data["connect_timeout"] == shared_sqlalchemy.DEFAULT_CONNECT_TIMEOUT_SEC
        assert mcp_data["connect_args"] == shared_connect_args

        for parsed in (shared_parsed, mcp_data["mcp_parsed"]):
            assert parsed["message"] == "연결 postgresql://[REDACTED]@postgres:5432/ops_flow"
            assert parsed["authorization"] == REDACTED_VALUE
            assert parsed["mcp_api_token"] == REDACTED_VALUE
            assert parsed["client_secret"] == REDACTED_VALUE
            assert parsed["litellm_master_key"] == REDACTED_VALUE
            assert parsed["nested"]["api_key"] == REDACTED_VALUE
            assert parsed["nested"]["X-Internal-Token"] == REDACTED_VALUE
            assert parsed["nested"]["dsn"] == "amqp://[REDACTED]@rabbitmq:5672/ops_flow"
            assert "exc_secret" not in parsed["exception"]
            assert "[REDACTED]" in parsed["exception"]
            assert parsed["lock_token"] == "lock-uuid-keep-visible"
            assert parsed["output_tokens"] == 42
