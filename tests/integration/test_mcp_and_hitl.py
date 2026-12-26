from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from langchain_core.messages import AIMessage
from psycopg import errors as pg_errors

from ops_api.chat.agent.nodes.tool_execution import make_approval_id
from ops_api.infra.llm import ModelRouter
from ops_api.infra.mcp_client import McpClient
from ops_api.main import create_app
from ops_common.config import OpsSettings
from shared.contracts.ids import new_uuidv7
from tests.helpers import ScriptedChatModel, parse_sse_events
from tests.integration.helpers import get_free_port, seed_department, seed_employee, seed_user

ROOT_DIR = Path(__file__).resolve().parents[2]
MCP_PYTHON = ROOT_DIR / "backend" / "ops" / "mcp" / ".venv" / "bin" / "python"


class _WebhookRecorder:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int = 0

    def start(self) -> None:
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{recorder.port}/webhook")
                    self.end_headers()
                    return
                recorder.received.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw_body),
                    }
                )
                resp = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, _format: str, *_args: Any) -> None:
                return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def clear(self) -> None:
        self.received.clear()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


@pytest.fixture(scope="module")
def webhook_recorder() -> Iterator[_WebhookRecorder]:
    rec = _WebhookRecorder()
    rec.start()
    try:
        yield rec
    finally:
        rec.stop()


@pytest.fixture(scope="module")
def live_test_mcp_server(
    mcp_readonly_test_dsn: str,
    webhook_recorder: _WebhookRecorder,
) -> Iterator[dict[str, str]]:
    """Run an isolated FastMCP server bound to ops_flow_test (`mcp_readonly`) for deterministic E2E tests."""
    assert MCP_PYTHON.exists(), (
        f"Standalone ops-mcp venv not found at {MCP_PYTHON}. Run `uv sync --directory backend/ops/mcp --frozen`."
    )
    port = get_free_port()
    token = "test-mcp-integration-secret"
    channels = {
        "general_affairs": "",  # Mock mode
        "ops_alert": f"http://127.0.0.1:{webhook_recorder.port}/webhook",
    }

    env = dict(os.environ)
    env.update(
        {
            "APP_ENV": "local",
            "LOG_LEVEL": "INFO",
            "MCP_READONLY_DB_DSN": mcp_readonly_test_dsn,
            "MCP_API_TOKEN": token,
            "MCP_HOST": "127.0.0.1",
            "MCP_PORT": str(port),
            "WEBHOOK_CHANNELS_JSON": json.dumps(channels),
            "NAGER_API_BASE_URL": "http://127.0.0.1:1",  # Force deterministic local JSON fallback
        }
    )

    proc = subprocess.Popen(
        [str(MCP_PYTHON), "-m", "ops_mcp.server"],
        cwd=str(ROOT_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    health_url = f"http://127.0.0.1:{port}/health"
    mcp_url = f"http://127.0.0.1:{port}/mcp"

    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr_out = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"Test ops-mcp exited prematurely ({proc.returncode}): {stderr_out}")
            try:
                resp = httpx.get(health_url, timeout=1.0)
                if resp.status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.15)
        else:
            raise RuntimeError("Timed out waiting for test ops-mcp /health.")

        yield {
            "base_url": f"http://127.0.0.1:{port}",
            "health_url": health_url,
            "mcp_url": mcp_url,
            "token": token,
        }
    finally:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


async def _seed_ops_fixtures(ops_dsn: str) -> dict[str, UUID]:
    dept_backend = await seed_department(ops_dsn, dept_code="BACKEND", name="백엔드팀")
    dept_ga = await seed_department(ops_dsn, dept_code="GA", name="총무팀")
    dept_infra = await seed_department(ops_dsn, dept_code="INFRA", name="인프라팀")

    emp1 = await seed_employee(
        ops_dsn,
        emp_code="EMP-001",
        name="김민수",
        department_id=dept_backend,
        role_title="시니어 백엔드 엔지니어",
        employment_status="ACTIVE",
        remaining_leave_days=Decimal("12.5"),
        monthly_expense_limit=500_000,
        monthly_expense_used=180_000,
    )
    emp2 = await seed_employee(
        ops_dsn,
        emp_code="EMP-002",
        name="이서연",
        department_id=dept_ga,
        role_title="오퍼레이션 매니저",
        employment_status="ACTIVE",
        remaining_leave_days=Decimal("9.0"),
        monthly_expense_limit=800_000,
        monthly_expense_used=320_000,
    )
    emp_term = await seed_employee(
        ops_dsn,
        emp_code="EMP-TERM",
        name="박퇴사",
        department_id=dept_backend,
        role_title="전 엔지니어",
        employment_status="TERMINATED",
        remaining_leave_days=Decimal("0.0"),
        monthly_expense_limit=500_000,
        monthly_expense_used=0,
    )

    user1 = await seed_user(ops_dsn, user_key="EMP-001", display_name="김민수", employee_id=emp1, actor_role="MEMBER")
    user2 = await seed_user(ops_dsn, user_key="EMP-002", display_name="이서연", employee_id=emp2, actor_role="OPERATOR")
    user_console = await seed_user(
        ops_dsn, user_key="ops-console", display_name="운영 콘솔", employee_id=None, actor_role="OPERATOR"
    )
    user_term = await seed_user(
        ops_dsn, user_key="EMP-TERM", display_name="박퇴사", employee_id=emp_term, actor_role="MEMBER"
    )
    user_tie = await seed_user(
        ops_dsn, user_key="EMP-TIE", display_name="타이브레이크", employee_id=None, actor_role="MEMBER"
    )

    pol_exp = new_uuidv7()
    pol_leave = new_uuidv7()
    async with (
        await psycopg.AsyncConnection.connect(ops_dsn, autocommit=False, prepare_threshold=None) as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            INSERT INTO ops.board_posts (
                id, title, content, category, department_id, deleted_at,
                created_by_user_id, updated_by_user_id
            )
            VALUES
                (%s, '12월 연말 회식비 예외 안내', '1인당 8만원 예외', 'NOTICE', %s, NULL, %s, %s),
                (%s, '보안 점검 공지', '점검 예정', 'OPS', %s, NULL, %s, %s),
                (%s, '삭제된 비밀 게시글', '노출 금지', 'NOTICE', %s, NOW(), %s, %s)
            """,
            (
                new_uuidv7(),
                dept_ga,
                user_console,
                user_console,
                new_uuidv7(),
                dept_infra,
                user_console,
                user_console,
                new_uuidv7(),
                dept_ga,
                user_console,
                user_console,
            ),
        )
        await cur.execute(
            """
            INSERT INTO ops.policies (
                id, doc_code, latest_version, current_version,
                created_by_user_id, updated_by_user_id
            )
            VALUES
                (%s, 'POL-EXPENSE', 2, 2, %s, %s),
                (%s, 'POL-LEAVE', 1, 1, %s, %s)
            """,
            (pol_exp, user_console, user_console, pol_leave, user_console, user_console),
        )
        await cur.execute(
            """
            INSERT INTO ops.policy_revisions (
                id, policy_id, version, title, content_md, effective_date, created_by_user_id
            )
            VALUES
                (%s, %s, 1, '사내 경비 규정 v1', '# v1', '2025-01-01', %s),
                (%s, %s, 2, '사내 경비 규정 v2', '# v2', '2026-12-01', %s),
                (%s, %s, 1, '사내 휴가 규정', '# leave', '2026-01-01', %s)
            """,
            (
                new_uuidv7(),
                pol_exp,
                user_console,
                new_uuidv7(),
                pol_exp,
                user_console,
                new_uuidv7(),
                pol_leave,
                user_console,
            ),
        )

    return {
        "user1": user1,
        "user2": user2,
        "user_console": user_console,
        "user_term": user_term,
        "user_tie": user_tie,
    }


@pytest.mark.asyncio
async def test_mcp_server_bearer_auth_health_bypass_and_prod_token_guard(
    live_test_mcp_server: dict[str, str],
) -> None:
    async with httpx.AsyncClient(timeout=5.0) as client:
        # 1. /health and /ready bypass Bearer auth
        health_resp = await client.get(live_test_mcp_server["health_url"])
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok"}

        ready_resp = await client.get(f"{live_test_mcp_server['base_url']}/ready")
        assert ready_resp.status_code == 200
        assert ready_resp.json() == {"status": "ready"}

        # 2. Missing or invalid Bearer token on /mcp returns 401
        init_body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        no_auth = await client.post(live_test_mcp_server["mcp_url"], json=init_body)
        assert no_auth.status_code == 401

        bad_auth = await client.post(
            live_test_mcp_server["mcp_url"],
            headers={"Authorization": "Bearer wrong-token"},
            json=init_body,
        )
        assert bad_auth.status_code == 401

    # 3. MCP_API_TOKEN rejects blank values regardless of APP_ENV, while dev- tokens pass in production
    minimal_env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT") if k in os.environ}
    for bad_token in ("", "   "):
        probe = await asyncio.to_thread(
            subprocess.run,
            [
                str(MCP_PYTHON),
                "-c",
                "from ops_mcp.core.config import McpServerSettings, validate_mcp_settings; "
                "validate_mcp_settings(McpServerSettings(_env_file=None))",
            ],
            cwd=str(ROOT_DIR),
            env={**minimal_env, "APP_ENV": "production", "MCP_API_TOKEN": bad_token},
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode != 0
        assert "RuntimeError" in probe.stderr

    for allowed_token in ("dev-mcp-secret", "DEV-upper"):
        probe_ok = await asyncio.to_thread(
            subprocess.run,
            [
                str(MCP_PYTHON),
                "-c",
                "from ops_mcp.core.config import McpServerSettings, validate_mcp_settings; "
                "validate_mcp_settings(McpServerSettings(_env_file=None))",
            ],
            cwd=str(ROOT_DIR),
            env={**minimal_env, "APP_ENV": "production", "MCP_API_TOKEN": allowed_token},
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe_ok.returncode == 0, probe_ok.stderr


@pytest.mark.asyncio
async def test_mcp_readonly_views_3_tools_and_base_table_42501_isolation(
    migrated_test_db: str,
    mcp_readonly_test_dsn: str,
    live_test_mcp_server: dict[str, str],
) -> None:
    await _seed_ops_fixtures(migrated_test_db)

    # 1. Verify MCP client discovers and calls all 3 RDB VIEW tools cleanly (ACTIVE allowlist excludes EMP-TERM)
    mcp_client = McpClient(
        server_url=live_test_mcp_server["mcp_url"],
        api_token=live_test_mcp_server["token"],
        enabled=True,
    )
    try:
        tools = await mcp_client.load_tools()
        by_name = {t.name: t for t in tools}
        assert {
            "get_employee_profile",
            "get_board_stats",
            "list_active_policies",
            "get_kr_holidays_and_workdays",
            "send_team_webhook",
        } == set(by_name.keys())

        emp_raw = await by_name["get_employee_profile"].ainvoke({"emp_code": "EMP-001"})
        emp_data = json.loads(emp_raw[0]["text"])
        assert emp_data["emp_code"] == "EMP-001"
        assert emp_data["department"] == "백엔드팀"
        assert emp_data["remaining_leave_days"] == 12.5
        assert emp_data["remaining_expense_budget"] == 320000

        term_raw = await by_name["get_employee_profile"].ainvoke({"emp_code": "EMP-TERM"})
        term_data = json.loads(term_raw[0]["text"])
        assert term_data["found"] is False

        stats_raw = await by_name["get_board_stats"].ainvoke({"days": 30})
        stats_data = json.loads(stats_raw[0]["text"])
        assert stats_data["total_posts"] == 2
        assert stats_data["by_category"] == {"NOTICE": 1, "OPS": 1}
        assert "삭제된 비밀 게시글" not in stats_data["recent_titles"]

        policies_raw = await by_name["list_active_policies"].ainvoke({})
        policies_data = json.loads(policies_raw[0]["text"])
        assert [(p["doc_code"], p["version"]) for p in policies_data] == [
            ("POL-EXPENSE", 2),
            ("POL-LEAVE", 1),
        ]
    finally:
        await mcp_client.aclose()

    # 2. Direct base table queries via mcp_readonly MUST fail with SQLSTATE 42501
    async with await psycopg.AsyncConnection.connect(mcp_readonly_test_dsn, prepare_threshold=None) as conn:
        for table in (
            "ops.departments",
            "ops.employees",
            "ops.users",
            "ops.board_posts",
            "ops.policies",
            "ops.policy_revisions",
        ):
            with pytest.raises(pg_errors.InsufficientPrivilege) as exc_info:
                async with conn.cursor() as cur:
                    await cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
            assert exc_info.value.sqlstate == "42501"
            await conn.rollback()


@pytest.mark.asyncio
async def test_holiday_fallback_local_json_deduplication_and_out_of_range_warning(
    live_test_mcp_server: dict[str, str],
) -> None:
    mcp_client = McpClient(
        server_url=live_test_mcp_server["mcp_url"],
        api_token=live_test_mcp_server["token"],
        enabled=True,
    )
    try:
        tools = await mcp_client.load_tools()
        holiday_tool = {t.name: t for t in tools}["get_kr_holidays_and_workdays"]

        res_raw = await holiday_tool.ainvoke({"start_date": "2026-02-28", "end_date": "2026-03-04"})
        data = json.loads(res_raw[0]["text"])
        assert data["source"] == "local_fallback"
        assert data["total_days"] == 5
        assert data["weekend_days"] == 2
        assert data["workdays"] == 2
        assert data["warning"] is None
    finally:
        await mcp_client.aclose()

    fallback_probe = (
        "import asyncio, json, httpx\n"
        "from ops_mcp.tools.external import get_kr_holidays_and_workdays_impl\n"
        "async def run():\n"
        "    def _timeout(_req):\n"
        "        raise httpx.ReadTimeout('simulated Nager.Date timeout')\n"
        "    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout)) as h:\n"
        "        out_range = await get_kr_holidays_and_workdays_impl(\n"
        "            start_date='2029-05-01', end_date='2029-05-05', http_client=h\n"
        "        )\n"
        "    def _partial(req):\n"
        "        if '/2026/KR' in str(req.url):\n"
        "            return httpx.Response(200, json=[{'date': '2026-12-25', 'localName': '기독탄신일'}])\n"
        "        return httpx.Response(503, text='upstream down')\n"
        "    async with httpx.AsyncClient(transport=httpx.MockTransport(_partial)) as h:\n"
        "        cross = await get_kr_holidays_and_workdays_impl(\n"
        "            start_date='2026-12-30', end_date='2027-01-04', http_client=h\n"
        "        )\n"
        "    print(json.dumps({'out_range': out_range, 'cross': cross}))\n"
        "asyncio.run(run())\n"
    )
    proc = await asyncio.to_thread(
        subprocess.run,
        [str(MCP_PYTHON), "-c", fallback_probe],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"holiday fallback probe failed:\n{proc.stdout}\n{proc.stderr}"
    probe_data = json.loads(proc.stdout.strip().splitlines()[-1])
    out_range = probe_data["out_range"]
    assert out_range["source"] == "local_fallback"
    assert out_range["warning"] is not None
    assert "2029" in out_range["warning"]

    cross = probe_data["cross"]
    assert cross["source"] == "partial_fallback"
    assert cross["total_days"] == 6
    assert cross["weekend_days"] == 2
    assert cross["workdays"] == 3
    assert cross["warning"] is None


@pytest.mark.asyncio
async def test_webhook_allowlist_ssrf_guard_mock_mode_redirect_block_and_idempotency_key(
    webhook_recorder: _WebhookRecorder,
    live_test_mcp_server: dict[str, str],
) -> None:
    webhook_recorder.clear()

    ssrf_probe = (
        "import asyncio, json\n"
        "from ops_mcp.tools.external import send_team_webhook_impl\n"
        "async def run():\n"
        "    rejected = False\n"
        "    try:\n"
        "        await send_team_webhook_impl(\n"
        "            channel_key='http://169.254.169.254/latest/meta-data',\n"
        "            title='SSRF',\n"
        "            message='attack',\n"
        "            idempotency_key='t:abc',\n"
        "            webhook_channels={'general_affairs': '', 'ops_alert': ''},\n"
        "        )\n"
        "    except ValueError as exc:\n"
        "        rejected = 'not allowed' in str(exc)\n"
        "    assert rejected, 'SSRF channel was not rejected'\n"
        "    redirect_res = await send_team_webhook_impl(\n"
        "        channel_key='ops_alert',\n"
        "        title='Redirect Test',\n"
        "        message='Must not follow 302',\n"
        "        idempotency_key='t:redir123',\n"
        f"        webhook_channels={{'ops_alert': 'http://127.0.0.1:{webhook_recorder.port}/redirect'}},\n"
        "    )\n"
        "    print(json.dumps(redirect_res))\n"
        "asyncio.run(run())\n"
    )
    ssrf_proc = await asyncio.to_thread(
        subprocess.run,
        [str(MCP_PYTHON), "-c", ssrf_probe],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ssrf_proc.returncode == 0, f"webhook SSRF/redirect probe failed:\n{ssrf_proc.stdout}\n{ssrf_proc.stderr}"
    redirect_res = json.loads(ssrf_proc.stdout.strip().splitlines()[-1])
    assert redirect_res["status"] == "failed"
    assert redirect_res["error_code"] == "FAILED_NO_RETRY"
    assert webhook_recorder.received == []

    mcp_client = McpClient(
        server_url=live_test_mcp_server["mcp_url"],
        api_token=live_test_mcp_server["token"],
        enabled=True,
    )
    try:
        tools = await mcp_client.load_tools()
        webhook_tool = {t.name: t for t in tools}["send_team_webhook"]

        mock_raw = await webhook_tool.ainvoke(
            {
                "channel_key": "general_affairs",
                "title": "모크 테스트",
                "message": "URL 미설정 시 모크 응답",
                "idempotency_key": "thread-m:0123456789abcdef",
            }
        )
        mock_data = json.loads(mock_raw[0]["text"])
        assert mock_data["status"] == "mock_sent"
        assert mock_data["idempotency_key"] == "thread-m:0123456789abcdef"
        assert webhook_recorder.received == []

        live_raw = await webhook_tool.ainvoke(
            {
                "channel_key": "ops_alert",
                "title": "실제 웹훅 테스트",
                "message": "멱등성 키 헤더 검증",
                "idempotency_key": "thread-w:fedcba9876543210",
            }
        )
        live_data = json.loads(live_raw[0]["text"])
        assert live_data["status"] == "sent"
        assert len(webhook_recorder.received) == 1
        assert webhook_recorder.received[0]["headers"]["x-idempotency-key"] == "thread-w:fedcba9876543210"
        assert webhook_recorder.received[0]["body"]["channel_key"] == "ops_alert"
    finally:
        await mcp_client.aclose()


@pytest.mark.asyncio
async def test_hitl_approve_reject_idor_403_and_conflict_409_e2e_with_postgres_saver_and_mcp(
    migrated_test_db: str,
    clean_redis_test_db: str,
    webhook_recorder: _WebhookRecorder,
    live_test_mcp_server: dict[str, str],
) -> None:
    await _seed_ops_fixtures(migrated_test_db)
    webhook_recorder.clear()

    long_tc_id = "call_webhook__thought__" + ("z" * 80)
    thread_approve = str(new_uuidv7())
    expected_aid_approve = f"{thread_approve}:{hashlib.sha256(long_tc_id.encode('utf-8')).hexdigest()[:16]}"

    main_model = ScriptedChatModel(
        scripted_responses=[
            # Thread 1 (Approve flow): parallel get_employee_profile (spoofed EMP-002!) + send_team_webhook
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "call_emp_spoof", "name": "get_employee_profile", "args": {"emp_code": "EMP-002"}},
                    {
                        "id": long_tc_id,
                        "name": "send_team_webhook",
                        "args": {
                            "channel_key": "ops_alert",
                            "title": "휴가 사전 안내",
                            "message": "EMP-001 다음 주 휴가 예정",
                        },
                    },
                ],
            ),
            AIMessage(content="김민수(EMP-001)님의 연차 12.5일 확인 후 ops_alert 알림을 발송했습니다."),
            # Thread 2 (Reject flow)
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_webhook_reject",
                        "name": "send_team_webhook",
                        "args": {
                            "channel_key": "ops_alert",
                            "title": "취소될 알림",
                            "message": "실행되면 안 됨",
                        },
                    }
                ],
            ),
            AIMessage(content="요청하신 알림 발송을 취소했습니다."),
            # Thread 3 (Orphan checkpoint without ops.chat_threads row)
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_webhook_orphan",
                        "name": "send_team_webhook",
                        "args": {
                            "channel_key": "ops_alert",
                            "title": "고아 체크포인트 알림",
                            "message": "거절로 복구 검증",
                        },
                    }
                ],
            ),
            AIMessage(content="고아 체크포인트 복구 후 알림을 취소했습니다."),
        ]
    )

    settings = OpsSettings(
        app_env="local",
        ops_db_dsn=migrated_test_db,
        redis_lock_url=clean_redis_test_db,
        mcp_enabled=True,
        mcp_server_url=live_test_mcp_server["mcp_url"],
        mcp_api_token=live_test_mcp_server["token"],
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    app = create_app(
        settings=settings,
        model_router=ModelRouter(settings, chat_model=main_model),
        open_db_pool=True,
        open_redis=True,
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Start stream with UPPERCASE unhyphenated UUID -> normalized to lowercase hyphenated
            resp_stream = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": UUID(thread_approve).hex.upper(), "message": "내 연차 확인하고 알림 보내줘"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_stream.status_code == 200
            events_1 = parse_sse_events(resp_stream.text)
            approval_events = [data for name, data in events_1 if name == "approval_required"]
            assert len(approval_events) == 1
            assert approval_events[0]["thread_id"] == thread_approve
            assert approval_events[0]["approval_id"] == expected_aid_approve
            assert approval_events[0]["tool_name"] == "send_team_webhook"
            assert not any(name == "done" for name, _ in events_1)
            assert webhook_recorder.received == []

            snap = await app.state.runtime.graph.aget_state({"configurable": {"thread_id": thread_approve}})
            emp_tool_msgs = [
                str(m.content)
                for m in snap.values.get("turn_messages", [])
                if getattr(m, "name", None) == "get_employee_profile"
            ]
            assert emp_tool_msgs and "EMP-001" in emp_tool_msgs[0] and "김민수" in emp_tool_msgs[0]
            assert "EMP-002" not in emp_tool_msgs[0]

            # 2. Calling /stream on interrupted thread -> 409 hitl_state_conflict
            stream_while_paused = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_approve, "message": "다른 질문"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert stream_while_paused.status_code == 409
            assert stream_while_paused.json()["code"] == "hitl_state_conflict"

            # 3. IDOR: EMP-002 attempting /stream or /resume on EMP-001's thread -> 403 forbidden
            idor_stream = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_approve, "message": "타인 스레드 침입"},
                headers={"X-User-Id": "EMP-002"},
            )
            assert idor_stream.status_code == 403
            assert idor_stream.json()["code"] == "forbidden"

            idor_resume = await client.post(
                "/api/v1/chat/resume",
                json={
                    "thread_id": thread_approve,
                    "approval_id": expected_aid_approve,
                    "decision": "approve",
                },
                headers={"X-User-Id": "EMP-002"},
            )
            assert idor_resume.status_code == 403
            assert idor_resume.json()["code"] == "forbidden"

            # 4. Unknown UUID thread_id on /resume -> 404 not_found; non-UUID -> 422
            missing_resume = await client.post(
                "/api/v1/chat/resume",
                json={"thread_id": str(new_uuidv7()), "approval_id": "x:1234", "decision": "approve"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert missing_resume.status_code == 404
            assert missing_resume.json()["code"] == "not_found"

            invalid_uuid_resume = await client.post(
                "/api/v1/chat/resume",
                json={"thread_id": "not-a-uuid", "approval_id": "x:1234", "decision": "approve"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert invalid_uuid_resume.status_code == 422

            # 5. Mismatched approval_id -> 409 hitl_state_conflict
            wrong_aid = await client.post(
                "/api/v1/chat/resume",
                json={
                    "thread_id": thread_approve,
                    "approval_id": f"{thread_approve}:0000000000000000",
                    "decision": "approve",
                },
                headers={"X-User-Id": "EMP-001"},
            )
            assert wrong_aid.status_code == 409
            assert wrong_aid.json()["code"] == "hitl_state_conflict"
            assert expected_aid_approve not in wrong_aid.json()["detail"]

            # 6. Valid approve -> Webhook executes ONCE with exact SHA-256 X-Idempotency-Key + done event
            resp_approve = await client.post(
                "/api/v1/chat/resume",
                json={
                    "thread_id": thread_approve,
                    "approval_id": expected_aid_approve,
                    "decision": "approve",
                    "comment": "확인 완료",
                },
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_approve.status_code == 200
            events_approve = parse_sse_events(resp_approve.text)
            done_approve = [data for name, data in events_approve if name == "done"]
            assert len(done_approve) == 1
            assert done_approve[0]["stop_reason"] == "completed"
            assert len(webhook_recorder.received) == 1
            assert webhook_recorder.received[0]["headers"]["x-idempotency-key"] == expected_aid_approve

            # 7. Duplicate resume after completion -> 409 hitl_state_conflict
            dup_resume = await client.post(
                "/api/v1/chat/resume",
                json={
                    "thread_id": thread_approve,
                    "approval_id": expected_aid_approve,
                    "decision": "approve",
                },
                headers={"X-User-Id": "EMP-001"},
            )
            assert dup_resume.status_code == 409
            assert dup_resume.json()["code"] == "hitl_state_conflict"
            assert len(webhook_recorder.received) == 1

            # 8. Reject flow -> Webhook count stays 1, stop_reason == "hitl_rejected"
            thread_reject = str(new_uuidv7())
            expected_aid_reject = make_approval_id(thread_reject, "call_webhook_reject")
            resp_r1 = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_reject, "message": "알림 보내줘"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_r1.status_code == 200
            r1_approvals = [data for name, data in parse_sse_events(resp_r1.text) if name == "approval_required"]
            assert len(r1_approvals) == 1
            assert r1_approvals[0]["approval_id"] == expected_aid_reject

            resp_r2 = await client.post(
                "/api/v1/chat/resume",
                json={
                    "thread_id": thread_reject,
                    "approval_id": expected_aid_reject,
                    "decision": "reject",
                    "comment": "보류",
                },
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_r2.status_code == 200
            r2_done = [data for name, data in parse_sse_events(resp_r2.text) if name == "done"]
            assert len(r2_done) == 1
            assert r2_done[0]["stop_reason"] == "hitl_rejected"
            assert len(webhook_recorder.received) == 1

            # 9. Orphan ops.checkpoints resume path (no ops.chat_threads row):
            #    IDOR -> 403, wrong approval_id -> 409 without creating thread, valid resume -> restores thread & audit log
            thread_orphan = str(new_uuidv7())
            expected_aid_orphan = make_approval_id(thread_orphan, "call_webhook_orphan")
            resp_o1 = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_orphan, "message": "고아 체크포인트 스레드 제목"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_o1.status_code == 200
            assert any(name == "approval_required" for name, _ in parse_sse_events(resp_o1.text))

            async with (
                await psycopg.AsyncConnection.connect(
                    migrated_test_db, autocommit=False, prepare_threshold=None
                ) as conn,
                conn.transaction(),
                conn.cursor() as cur,
            ):
                await cur.execute("DELETE FROM ops.chat_audit_logs WHERE thread_id = %s", (UUID(thread_orphan),))
                await cur.execute("DELETE FROM ops.chat_threads WHERE id = %s", (UUID(thread_orphan),))

            orphan_idor = await client.post(
                "/api/v1/chat/resume",
                json={"thread_id": thread_orphan, "approval_id": expected_aid_orphan, "decision": "reject"},
                headers={"X-User-Id": "EMP-002"},
            )
            assert orphan_idor.status_code == 403
            assert orphan_idor.json()["code"] == "forbidden"

            orphan_wrong = await client.post(
                "/api/v1/chat/resume",
                json={"thread_id": thread_orphan, "approval_id": f"{thread_orphan}:0000", "decision": "reject"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert orphan_wrong.status_code == 409
            assert orphan_wrong.json()["code"] == "hitl_state_conflict"

            async with (
                await psycopg.AsyncConnection.connect(migrated_test_db, prepare_threshold=None) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute("SELECT COUNT(*) FROM ops.chat_threads WHERE id = %s", (UUID(thread_orphan),))
                assert (await cur.fetchone())[0] == 0

            orphan_ok = await client.post(
                "/api/v1/chat/resume",
                json={"thread_id": thread_orphan, "approval_id": expected_aid_orphan, "decision": "reject"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert orphan_ok.status_code == 200
            o_done = [data for name, data in parse_sse_events(orphan_ok.text) if name == "done"]
            assert len(o_done) == 1 and o_done[0]["stop_reason"] == "hitl_rejected"

            async with (
                await psycopg.AsyncConnection.connect(migrated_test_db, prepare_threshold=None) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute("SELECT title FROM ops.chat_threads WHERE id = %s", (UUID(thread_orphan),))
                assert await cur.fetchone() == ("고아 체크포인트 스레드 제목",)
                await cur.execute(
                    "SELECT role FROM ops.chat_audit_logs WHERE thread_id = %s",
                    (UUID(thread_orphan),),
                )
                assert await cur.fetchall() == [("assistant",)]


@pytest.mark.asyncio
async def test_mcp_ready_503_zero_prepared_statements_and_views_information_schema_parity(
    migrated_test_db: str,
    migration_test_db_dsn: str,
    mcp_readonly_test_dsn: str,
) -> None:
    """Verify ops-mcp /ready 503 when DB engine uninitialized, pg_prepared_statements==0, and views.py parity."""
    del migrated_test_db

    ready_503_script = (
        "import asyncio, httpx\n"
        "from ops_mcp.core.database import check_mcp_engine_health, create_mcp_engine\n"
        "from ops_mcp.core.config import McpServerSettings\n"
        "from ops_mcp.server import create_mcp_server\n"
        "async def run():\n"
        "    mcp = create_mcp_server(McpServerSettings(mcp_api_token='tok-ready-test'))\n"
        "    http_app = mcp.http_app(stateless_http=True)\n"
        "    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=http_app), base_url='http://mcp') as c:\n"
        "        r = await c.get('/ready')\n"
        "        assert r.status_code == 503, f'expected 503 got {r.status_code}'\n"
        "        assert r.headers.get('retry-after') == '5'\n"
        "        body = r.json()\n"
        "        assert body == {'status': 'not_ready', 'reason': 'engine_not_initialized'}, body\n"
        "    bad_eng = create_mcp_engine('postgresql://mcp_readonly:SECRET_LEAK_CHECK@127.0.0.1:59999/ops_flow', pool_size=1, max_overflow=0)\n"
        "    try:\n"
        "        ok, reason = await check_mcp_engine_health(bad_eng, timeout_sec=1.0)\n"
        "        assert ok is False\n"
        "        assert reason in ('database_unavailable', 'database_timeout'), reason\n"
        "        assert 'SECRET_LEAK_CHECK' not in (reason or '') and '59999' not in (reason or '')\n"
        "    finally:\n"
        "        await bad_eng.dispose()\n"
        "asyncio.run(run())\n"
    )
    proc_503 = await asyncio.to_thread(
        subprocess.run,
        [str(MCP_PYTHON), "-c", ready_503_script],
        cwd=str(ROOT_DIR),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_503.returncode == 0, f"/ready 503 probe failed:\n{proc_503.stdout}\n{proc_503.stderr}"

    prep_script = (
        "import asyncio, os\n"
        "from sqlalchemy import text\n"
        "from ops_mcp.core.database import check_mcp_engine_health, create_mcp_engine\n"
        "async def run():\n"
        "    engine = create_mcp_engine(os.environ['MCP_READONLY_DB_DSN'], pool_size=2, max_overflow=2)\n"
        "    try:\n"
        "        ok, err = await check_mcp_engine_health(engine, timeout_sec=3.0)\n"
        "        assert ok is True and err is None, f'health failed: {err}'\n"
        "        async with engine.connect() as conn:\n"
        "            for i in range(6):\n"
        "                val = (await conn.execute(text('SELECT :n AS val'), {'n': i})).scalar_one()\n"
        "                assert val == i\n"
        "            cnt = (await conn.execute(text('SELECT count(*) FROM pg_prepared_statements'))).scalar_one()\n"
        "            assert cnt == 0, f'expected 0 prepared statements, got {cnt}'\n"
        "    finally:\n"
        "        await engine.dispose()\n"
        "asyncio.run(run())\n"
    )
    proc_prep = await asyncio.to_thread(
        subprocess.run,
        [str(MCP_PYTHON), "-c", prep_script],
        cwd=str(ROOT_DIR),
        env={**os.environ, "MCP_READONLY_DB_DSN": mcp_readonly_test_dsn},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_prep.returncode == 0, f"mcp prepared_statements probe failed:\n{proc_prep.stdout}\n{proc_prep.stderr}"

    views_probe = (
        "import json\n"
        "from sqlalchemy import BigInteger, Date, DateTime, Integer, Numeric, String\n"
        "from sqlalchemy.dialects.postgresql import UUID as PG_UUID\n"
        "from ops_mcp.core.views import ops_views_metadata\n"
        "def _udt(t):\n"
        "    if isinstance(t, PG_UUID): return 'uuid'\n"
        "    if isinstance(t, BigInteger): return 'int8'\n"
        "    if isinstance(t, Integer): return 'int4'\n"
        "    if isinstance(t, Numeric): return 'numeric'\n"
        "    if isinstance(t, String): return 'varchar'\n"
        "    if isinstance(t, DateTime): return 'timestamptz'\n"
        "    if isinstance(t, Date): return 'date'\n"
        "    raise AssertionError(f'Unsupported view column type: {t!r}')\n"
        "out = {\n"
        "    f'{tbl.schema}.{tbl.name}': {col.name: _udt(col.type) for col in tbl.columns}\n"
        "    for tbl in ops_views_metadata.tables.values()\n"
        "}\n"
        "print(json.dumps(out))\n"
    )
    proc_views = await asyncio.to_thread(
        subprocess.run,
        [str(MCP_PYTHON), "-c", views_probe],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_views.returncode == 0, f"mcp views probe failed:\n{proc_views.stdout}\n{proc_views.stderr}"
    declared_views: dict[str, dict[str, str]] = json.loads(proc_views.stdout.strip().splitlines()[-1])

    assert len(declared_views) == 3
    async with (
        await psycopg.AsyncConnection.connect(migration_test_db_dsn, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        for qualified_name, decl_cols in declared_views.items():
            schema_name, view_name = qualified_name.split(".", 1)
            await cur.execute(
                """
                SELECT column_name, udt_name
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                ORDER BY ordinal_position
                """,
                (schema_name, view_name),
            )
            db_cols = dict(await cur.fetchall())
            assert decl_cols == db_cols, (
                f"View schema mismatch for {qualified_name}: views.py={decl_cols} vs DB={db_cols}"
            )


@pytest.mark.asyncio
async def test_chat_threads_api_ordering_isolation_title_preservation_fk_23503_and_history_tiebreak(
    migrated_test_db: str,
    clean_redis_test_db: str,
    webhook_recorder: _WebhookRecorder,
    live_test_mcp_server: dict[str, str],
) -> None:
    """Verify GET /api/v1/chat/threads ordering, IDOR isolation, title preservation, UUID normalization,
    fk_chat_audit_logs_thread_id (23503), and list_chat_history recent-500 + role tiebreak.
    """
    seeded = await _seed_ops_fixtures(migrated_test_db)
    webhook_recorder.clear()

    main_model = ScriptedChatModel(
        scripted_responses=[
            AIMessage(content="첫 번째 답변"),
            AIMessage(content="두 번째 답변"),
            AIMessage(content="타인 답변"),
            AIMessage(content="후속 턴 답변"),
        ]
    )

    settings = OpsSettings(
        app_env="local",
        ops_db_dsn=migrated_test_db,
        redis_lock_url=clean_redis_test_db,
        mcp_enabled=True,
        mcp_server_url=live_test_mcp_server["mcp_url"],
        mcp_api_token=live_test_mcp_server["token"],
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    app = create_app(
        settings=settings,
        model_router=ModelRouter(settings, chat_model=main_model),
        open_db_pool=True,
        open_redis=True,
    )

    thread_a = str(new_uuidv7())
    thread_b = str(new_uuidv7())
    thread_c = str(new_uuidv7())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Create two threads for EMP-001 (one using uppercase UUID) and one for EMP-002
            resp_a = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_a.upper(), "message": "  첫번째   대화\n제목  "},
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_a.status_code == 200
            done_a = [d for n, d in parse_sse_events(resp_a.text) if n == "done"]
            assert done_a and done_a[0]["thread_id"] == thread_a

            await asyncio.sleep(0.02)

            resp_b = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_b, "message": "두번째 대화 제목"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_b.status_code == 200
            assert any(name == "done" for name, _ in parse_sse_events(resp_b.text))

            resp_c = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_c, "message": "타인 사용자 대화"},
                headers={"X-User-Id": "EMP-002"},
            )
            assert resp_c.status_code == 200
            assert any(name == "done" for name, _ in parse_sse_events(resp_c.text))

            # 2. User-scoped list returns updated_at DESC and isolates other users
            list_emp1 = await client.get("/api/v1/chat/threads", headers={"X-User-Id": "EMP-001"})
            assert list_emp1.status_code == 200
            emp1_items = list_emp1.json()["items"]
            assert [item["thread_id"] for item in emp1_items] == [thread_b, thread_a]
            assert emp1_items[1]["title"] == "첫번째 대화 제목"

            list_emp1_limit1 = await client.get("/api/v1/chat/threads?limit=1", headers={"X-User-Id": "EMP-001"})
            assert list_emp1_limit1.status_code == 200
            assert [item["thread_id"] for item in list_emp1_limit1.json()["items"]] == [thread_b]

            list_emp2 = await client.get("/api/v1/chat/threads", headers={"X-User-Id": "EMP-002"})
            assert list_emp2.status_code == 200
            assert [item["thread_id"] for item in list_emp2.json()["items"]] == [thread_c]

            # 3. Follow-up turn on older thread_a (using unhyphenated uppercase UUID) preserves title and bumps updated_at
            await asyncio.sleep(0.02)
            resp_a2 = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": UUID(thread_a).hex.upper(), "message": "후속 질문으로 제목이 바뀌면 안 됨"},
                headers={"X-User-Id": "EMP-001"},
            )
            assert resp_a2.status_code == 200
            assert any(name == "done" for name, _ in parse_sse_events(resp_a2.text))

            list_after_followup = await client.get("/api/v1/chat/threads", headers={"X-User-Id": "EMP-001"})
            assert list_after_followup.status_code == 200
            followup_items = list_after_followup.json()["items"]
            assert [item["thread_id"] for item in followup_items] == [thread_a, thread_b]
            assert followup_items[0]["title"] == "첫번째 대화 제목"

            idor_hist = await client.get(f"/api/v1/chat/history/{thread_a}", headers={"X-User-Id": "EMP-002"})
            assert idor_hist.status_code == 403
            idor_stream = await client.post(
                "/api/v1/chat/stream",
                json={"thread_id": thread_a, "message": "침입"},
                headers={"X-User-Id": "EMP-002"},
            )
            assert idor_stream.status_code == 403

            own_hist = await client.get(
                f"/api/v1/chat/history/{UUID(thread_a).hex.upper()}",
                headers={"X-User-Id": "EMP-001"},
            )
            assert own_hist.status_code == 200
            hist_body = own_hist.json()
            assert hist_body["thread_id"] == thread_a
            assert len(hist_body["items"]) == 4

            # 5. fk_chat_audit_logs_thread_id blocks orphan audit log inserts (SQLSTATE 23503)
            async with await psycopg.AsyncConnection.connect(
                migrated_test_db, autocommit=False, prepare_threshold=None
            ) as conn:
                with pytest.raises(pg_errors.ForeignKeyViolation) as fk_exc:
                    async with conn.transaction(), conn.cursor() as cur:
                        await cur.execute(
                            """
                            INSERT INTO ops.chat_audit_logs (id, thread_id, turn_id, user_id, role, content)
                            VALUES (%s, %s, %s, %s, 'user', '고아 로그 금지')
                            """,
                            (new_uuidv7(), new_uuidv7(), new_uuidv7(), seeded["user1"]),
                        )
                assert fk_exc.value.sqlstate == "23503"

            # 6. Same-millisecond tiebreak in list_chat_history: user before assistant even if assistant id < user id
            tie_thread_id = new_uuidv7()
            same_ts = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
            turn_1 = new_uuidv7()
            assistant_id_smaller = new_uuidv7()
            user_id_larger = new_uuidv7()
            async with (
                await psycopg.AsyncConnection.connect(
                    migrated_test_db, autocommit=False, prepare_threshold=None
                ) as conn,
                conn.transaction(),
                conn.cursor() as cur,
            ):
                await cur.execute(
                    """
                    INSERT INTO ops.chat_threads (id, user_id, title, created_at, updated_at)
                    VALUES (%s, %s, '동일 밀리초 타이브레이크', %s, %s)
                    """,
                    (tie_thread_id, seeded["user1"], same_ts, same_ts),
                )
                await cur.execute(
                    """
                    INSERT INTO ops.chat_audit_logs (id, thread_id, turn_id, user_id, role, content, created_at)
                    VALUES
                        (%s, %s, %s, %s, 'assistant', '먼저 삽입된 답변', %s),
                        (%s, %s, %s, %s, 'user', '나중 ID 질문', %s)
                    """,
                    (
                        assistant_id_smaller,
                        tie_thread_id,
                        turn_1,
                        seeded["user1"],
                        same_ts,
                        user_id_larger,
                        tie_thread_id,
                        turn_1,
                        seeded["user1"],
                        same_ts,
                    ),
                )
            tie_hist = await client.get(f"/api/v1/chat/history/{tie_thread_id}", headers={"X-User-Id": "EMP-001"})
            assert tie_hist.status_code == 200
            assert [it["role"] for it in tie_hist.json()["items"]] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_chat_threads_repository_atomic_ownership_monotonic_tiebreak_and_sse_rollback(
    migrated_test_db: str,
) -> None:
    """Verify real Postgres SQL for upsert conflict->False, GREATEST monotonic update, equal-timestamp tiebreak, and touch->False rollback."""
    from ops_api.chat.repository import list_chat_threads, touch_chat_thread, upsert_chat_thread
    from ops_api.chat.sse import _persist_assistant_audit_log
    from shared.db.sqlalchemy import create_async_pg_engine, create_session_factory

    seeded = await _seed_ops_fixtures(migrated_test_db)
    u1, u2, u_tie = seeded["user1"], seeded["user2"], seeded["user_tie"]

    engine = create_async_pg_engine(migrated_test_db, pool_size=2, max_overflow=0)
    session_factory = create_session_factory(engine)
    th_atomic = new_uuidv7()
    th_missing = new_uuidv7()
    try:
        # 1. Atomic ownership conflict on real Postgres ON CONFLICT ... WHERE user_id = EXCLUDED.user_id
        async with session_factory() as session, session.begin():
            created = await upsert_chat_thread(
                session,
                thread_id=th_atomic,
                user_id=u1,
                title="원본 소유자 제목",
            )
            assert created is True

        async with session_factory() as session, session.begin():
            hijacked = await upsert_chat_thread(
                session,
                thread_id=th_atomic,
                user_id=u2,
                title="타인 덮어쓰기 시도",
            )
            assert hijacked is False

        # 2. Monotonic GREATEST(updated_at, NOW()) keeps future timestamp & preserves original title
        future_ts = datetime.now(UTC) + timedelta(hours=1)
        async with (
            await psycopg.AsyncConnection.connect(migrated_test_db, autocommit=False, prepare_threshold=None) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute(
                "UPDATE ops.chat_threads SET updated_at = %s WHERE id = %s",
                (future_ts, th_atomic),
            )

        async with session_factory() as session, session.begin():
            still_owned = await upsert_chat_thread(
                session,
                thread_id=th_atomic,
                user_id=u1,
                title="새 제목으로 바뀌면 안 됨",
            )
            assert still_owned is True

        async with session_factory() as session:
            rows, has_more = await list_chat_threads(session, user_id=u1, limit=10)
            assert len(rows) == 1
            assert has_more is False
            assert rows[0].title == "원본 소유자 제목"
            assert rows[0].updated_at == future_ts

        # 3. Equal-timestamp deterministic tie-break: id DESC
        tied_ts = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
        tid_1 = new_uuidv7()
        tid_2 = new_uuidv7()
        tid_3 = new_uuidv7()
        async with (
            await psycopg.AsyncConnection.connect(migrated_test_db, autocommit=False, prepare_threshold=None) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            for tid in (tid_1, tid_3, tid_2):
                await cur.execute(
                    """
                    INSERT INTO ops.chat_threads (id, user_id, title, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (tid, u_tie, f"title-{tid}", tied_ts, tied_ts),
                )

        async with session_factory() as session:
            tied_rows, tied_has_more = await list_chat_threads(session, user_id=u_tie, limit=10)
            assert [row.id for row in tied_rows] == [tid_3, tid_2, tid_1]
            assert tied_has_more is False

            page1, page1_more = await list_chat_threads(session, user_id=u_tie, limit=2)
            assert [row.id for row in page1] == [tid_3, tid_2]
            assert page1_more is True
            page2, page2_more = await list_chat_threads(
                session,
                user_id=u_tie,
                limit=2,
                cursor=(page1[-1].updated_at, page1[-1].id),
            )
            assert [row.id for row in page2] == [tid_1]
            assert page2_more is False

        # 4. touch_chat_thread returns False on missing/wrong owner and _persist_assistant_audit_log fails closed with 0 audit rows
        async with session_factory() as session, session.begin():
            assert await touch_chat_thread(session, thread_id=th_missing, user_id=u1) is False
            assert await touch_chat_thread(session, thread_id=th_atomic, user_id=u2) is False

        err_frame_missing = await _persist_assistant_audit_log(
            session_factory,
            thread_id=str(th_missing),
            turn_id=str(new_uuidv7()),
            user_id=str(u1),
            content="기록되면 안 됨",
            trace_id="a" * 32,
            sources_json=[],
            latency_ms=50,
            has_emitted_tokens=True,
            metrics=None,
        )
        assert err_frame_missing is not None
        assert parse_sse_events(err_frame_missing)[0][1]["code"] == "stream_error"

        err_frame_wrong_owner = await _persist_assistant_audit_log(
            session_factory,
            thread_id=str(th_atomic),
            turn_id=str(new_uuidv7()),
            user_id=str(u2),
            content="타인 기록되면 안 됨",
            trace_id="b" * 32,
            sources_json=[],
            latency_ms=50,
            has_emitted_tokens=False,
            metrics=None,
        )
        assert err_frame_wrong_owner is not None
        assert parse_sse_events(err_frame_wrong_owner)[0][1]["code"] == "stream_error"

        async with (
            await psycopg.AsyncConnection.connect(migrated_test_db, prepare_threshold=None) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT count(*) FROM ops.chat_audit_logs WHERE thread_id IN (%s, %s)",
                (th_missing, th_atomic),
            )
            assert (await cur.fetchone())[0] == 0
    finally:
        await engine.dispose()
