from __future__ import annotations

import asyncio
import socket
import time
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg

from app.knowledge.common.config import RetrievalSettings
from app.ops.common.config import OpsSettings
from app.shared.broker.rabbitmq import declare_knowledge_topology
from app.shared.contracts.ids import new_uuidv7

OPERATOR_HEADERS = {"X-User-Id": "EMP-002"}
MEMBER_HEADERS = {"X-User-Id": "EMP-001"}
OPS_CONSOLE_HEADERS = {"X-User-Id": "ops-console"}
INTERNAL_TOKEN = "test-internal-token"
INTERNAL_AUTH_HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
SCENARIO2_QUERY = "사내 규정 제4조 2항 경비 한도랑 방금 총무팀이 공지 게시판에 올린 12월 회식 예외 안내 알려줘."


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_ops_settings(ops_dsn: str, *, app_env: str = "local", default_user_id: str = "EMP-001") -> OpsSettings:
    return OpsSettings(
        app_env=app_env,
        ops_db_dsn=ops_dsn,
        default_user_id=default_user_id,
        internal_api_token=INTERNAL_TOKEN,
        retrieval_service_url="http://retrieval-test",
        langfuse_public_key="",
        langfuse_secret_key="",
    )


def make_retrieval_settings(
    knowledge_dsn: str,
    *,
    allow_eval_search_mode: bool = True,
) -> RetrievalSettings:
    return RetrievalSettings(
        app_env="local",
        knowledge_db_dsn=knowledge_dsn,
        internal_api_token=INTERNAL_TOKEN,
        allow_eval_search_mode=allow_eval_search_mode,
        litellm_ml_base_url="http://mock-litellm:4000",
        litellm_master_key="dev-litellm-master-key",
    )


async def seed_department(
    ops_dsn: str,
    *,
    dept_code: str,
    name: str,
    is_active: bool = True,
) -> UUID:
    dept_id = new_uuidv7()
    async with (
        await psycopg.AsyncConnection.connect(ops_dsn, autocommit=False, prepare_threshold=None) as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            INSERT INTO ops.departments (id, dept_code, name, is_active)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (dept_code) DO NOTHING
            RETURNING id
            """,
            (dept_id, dept_code, name, is_active),
        )
        row = await cur.fetchone()
        if row is not None:
            return UUID(str(row[0]))
        await cur.execute("SELECT id FROM ops.departments WHERE dept_code = %s", (dept_code,))
        existing = await cur.fetchone()
        assert existing is not None
        return UUID(str(existing[0]))


async def seed_employee(
    ops_dsn: str,
    *,
    emp_code: str,
    name: str,
    department_id: UUID,
    role_title: str = "엔지니어",
    employment_status: str = "ACTIVE",
    remaining_leave_days: Decimal | float = Decimal("12.5"),
    monthly_expense_limit: int = 500_000,
    monthly_expense_used: int = 180_000,
) -> UUID:
    emp_id = new_uuidv7()
    async with (
        await psycopg.AsyncConnection.connect(ops_dsn, autocommit=False, prepare_threshold=None) as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            INSERT INTO ops.employees (
                id, emp_code, name, department_id, role_title, employment_status,
                remaining_leave_days, monthly_expense_limit, monthly_expense_used
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (emp_code) DO NOTHING
            RETURNING id
            """,
            (
                emp_id,
                emp_code,
                name,
                department_id,
                role_title,
                employment_status,
                remaining_leave_days,
                monthly_expense_limit,
                monthly_expense_used,
            ),
        )
        row = await cur.fetchone()
        if row is not None:
            return UUID(str(row[0]))
        await cur.execute("SELECT id FROM ops.employees WHERE emp_code = %s", (emp_code,))
        existing = await cur.fetchone()
        assert existing is not None
        return UUID(str(existing[0]))


async def seed_user(
    ops_dsn: str,
    *,
    user_key: str,
    display_name: str,
    employee_id: UUID | None = None,
    actor_role: str = "MEMBER",
    status: str = "ACTIVE",
) -> UUID:
    user_id = new_uuidv7()
    async with (
        await psycopg.AsyncConnection.connect(ops_dsn, autocommit=False, prepare_threshold=None) as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            INSERT INTO ops.users (id, user_key, display_name, employee_id, actor_role, status)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_key) DO NOTHING
            RETURNING id
            """,
            (user_id, user_key, display_name, employee_id, actor_role, status),
        )
        row = await cur.fetchone()
        if row is not None:
            return UUID(str(row[0]))
        await cur.execute("SELECT id FROM ops.users WHERE user_key = %s", (user_key,))
        existing = await cur.fetchone()
        assert existing is not None
        return UUID(str(existing[0]))


async def seed_standard_identities(ops_dsn: str) -> dict[str, UUID]:
    """통합 테스트용 표준 부서(GA, BACKEND, LEGACY)·직원·사용자(MEMBER/OPERATOR/비직원/퇴사자/비활성)를 시드한다."""
    ga_id = await seed_department(ops_dsn, dept_code="GA", name="총무팀", is_active=True)
    backend_id = await seed_department(ops_dsn, dept_code="BACKEND", name="백엔드팀", is_active=True)
    legacy_id = await seed_department(ops_dsn, dept_code="LEGACY", name="구사업부", is_active=False)

    emp1_id = await seed_employee(
        ops_dsn,
        emp_code="EMP-001",
        name="김백엔드",
        department_id=backend_id,
        role_title="시니어 엔지니어",
        employment_status="ACTIVE",
        remaining_leave_days=Decimal("12.5"),
        monthly_expense_limit=500_000,
        monthly_expense_used=180_000,
    )
    emp2_id = await seed_employee(
        ops_dsn,
        emp_code="EMP-002",
        name="이서연",
        department_id=ga_id,
        role_title="오퍼레이션 매니저",
        employment_status="ACTIVE",
        remaining_leave_days=Decimal("10.0"),
        monthly_expense_limit=600_000,
        monthly_expense_used=200_000,
    )
    emp_term_id = await seed_employee(
        ops_dsn,
        emp_code="EMP-TERM",
        name="박퇴사",
        department_id=backend_id,
        role_title="전 엔지니어",
        employment_status="TERMINATED",
        remaining_leave_days=Decimal("0.0"),
        monthly_expense_limit=300_000,
        monthly_expense_used=0,
    )

    u_emp1 = await seed_user(
        ops_dsn,
        user_key="EMP-001",
        display_name="김백엔드",
        employee_id=emp1_id,
        actor_role="MEMBER",
        status="ACTIVE",
    )
    u_emp2 = await seed_user(
        ops_dsn,
        user_key="EMP-002",
        display_name="이서연",
        employee_id=emp2_id,
        actor_role="OPERATOR",
        status="ACTIVE",
    )
    u_console = await seed_user(
        ops_dsn,
        user_key="ops-console",
        display_name="운영 콘솔 (직원 미연결)",
        employee_id=None,
        actor_role="OPERATOR",
        status="ACTIVE",
    )
    u_term = await seed_user(
        ops_dsn,
        user_key="EMP-TERM",
        display_name="박퇴사",
        employee_id=emp_term_id,
        actor_role="MEMBER",
        status="ACTIVE",
    )
    u_inactive = await seed_user(
        ops_dsn,
        user_key="EMP-INACTIVE",
        display_name="비활성계정",
        employee_id=None,
        actor_role="MEMBER",
        status="INACTIVE",
    )
    return {
        "dept_ga": ga_id,
        "dept_backend": backend_id,
        "dept_legacy": legacy_id,
        "emp_001": emp1_id,
        "emp_002": emp2_id,
        "emp_term": emp_term_id,
        "user_emp1": u_emp1,
        "user_emp2": u_emp2,
        "user_console": u_console,
        "user_term": u_term,
        "user_inactive": u_inactive,
    }


async def wait_until(
    predicate: Any,
    *,
    timeout_sec: float = 5.0,
    interval_sec: float = 0.05,
    description: str = "condition",
) -> Any:
    deadline = time.perf_counter() + timeout_sec
    last_val: Any = None
    while time.perf_counter() < deadline:
        last_val = await predicate()
        if last_val:
            return last_val
        await asyncio.sleep(interval_sec)
    raise AssertionError(f"Timed out after {timeout_sec:.1f}s waiting for {description} (last={last_val!r})")


async def get_queue_one_message(amqp_url: str, queue_name: str, *, timeout_sec: float = 5.0) -> Any:
    import aio_pika

    conn = await aio_pika.connect_robust(amqp_url, timeout=5.0)
    try:
        ch = await conn.channel()
        topology = await declare_knowledge_topology(ch)
        queue = topology[queue_name]
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            msg = await queue.get(fail=False)
            if msg is not None:
                await msg.ack()
                return msg
            await asyncio.sleep(0.05)
        raise AssertionError(f"No message appeared in queue '{queue_name}' within {timeout_sec:.1f}s")
    finally:
        await conn.close()
