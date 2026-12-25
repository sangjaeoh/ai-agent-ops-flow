from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, cast

import httpx
import psycopg
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts._common import ROOT_DIR, ensure_root_on_sys_path, resolve_postgres_dsn

ensure_root_on_sys_path()

from app.shared.contracts.content import compute_content_hash, format_board_post_content
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import (
    EventMetadata,
    EventPayload,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.contracts.ids import new_uuidv7

DEFAULT_SEED_DIR = ROOT_DIR / "data" / "seed"
_SEED_ACTOR_USER_KEY = "ops-console"


class _SeedSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ops_db_dsn: str = ""
    ops_api_rw_password: str = "ops_rw_pass"  # noqa: S105  # local dev seed fallback
    postgres_db: str = "ops_flow"
    postgres_host_port: int = 5432
    api_host_port: int = 8000


def resolve_default_api_url() -> str:
    port_env = os.environ.get("API_HOST_PORT", "").strip()
    if port_env.isdigit():
        return f"http://localhost:{port_env}"
    return f"http://localhost:{_SeedSettings().api_host_port}"


def resolve_ops_dsn(cli_dsn: str | None = None) -> str:
    settings = _SeedSettings()
    return resolve_postgres_dsn(
        cli_dsn=cli_dsn,
        configured_dsn=settings.ops_db_dsn,
        default_password=settings.ops_api_rw_password,
        default_db=settings.postgres_db,
        default_host_port=settings.postgres_host_port,
    )


async def _insert_outbox_event(cur: psycopg.AsyncCursor[Any], event: KnowledgeSyncEvent) -> None:
    serialize_event_checked(event)
    if event.payload is None:
        raise RuntimeError("Expected UPSERT KnowledgeSyncEvent payload to be non-null.")
    await cur.execute(
        """
        INSERT INTO ops.domain_outbox (
            id, source_type, source_key, source_version,
            op_type, trace_id, payload_json, content_hash, status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'PENDING')
        """,
        (
            event.event_id,
            event.source_type,
            event.source_key,
            event.source_version,
            event.op_type,
            event.trace_id,
            json.dumps(event.payload.model_dump(mode="json"), ensure_ascii=False),
            event.content_hash,
        ),
    )


async def _seed_departments(
    cur: psycopg.AsyncCursor[Any],
    departments: list[dict[str, Any]],
) -> tuple[int, dict[str, tuple[uuid.UUID, str]]]:
    inserted = 0
    for dept in departments:
        dept_code = str(dept["dept_code"]).strip().upper()
        name = str(dept["name"]).strip()
        await cur.execute(
            """
            INSERT INTO ops.departments (id, dept_code, name, is_active)
            VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (dept_code) DO NOTHING
            RETURNING id
            """,
            (new_uuidv7(), dept_code, name),
        )
        if await cur.fetchone() is not None:
            inserted += 1

    await cur.execute("SELECT id, dept_code, name FROM ops.departments")
    rows = await cur.fetchall()
    dept_map = {str(row[1]): (cast(uuid.UUID, row[0]), str(row[2])) for row in rows}
    return inserted, dept_map


async def _seed_employees(
    cur: psycopg.AsyncCursor[Any],
    employees: list[dict[str, Any]],
    dept_map: dict[str, tuple[uuid.UUID, str]],
) -> tuple[int, dict[str, uuid.UUID]]:
    inserted = 0
    for emp in employees:
        dept_code = str(emp["dept_code"]).strip().upper()
        dept_id, _dept_name = dept_map[dept_code]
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
                new_uuidv7(),
                str(emp["emp_code"]).strip(),
                str(emp["name"]).strip(),
                dept_id,
                str(emp["role_title"]).strip(),
                str(emp.get("employment_status", "ACTIVE")).strip(),
                emp["remaining_leave_days"],
                int(emp["monthly_expense_limit"]),
                int(emp["monthly_expense_used"]),
            ),
        )
        if await cur.fetchone() is not None:
            inserted += 1

    await cur.execute("SELECT id, emp_code FROM ops.employees")
    rows = await cur.fetchall()
    emp_map = {str(row[1]): cast(uuid.UUID, row[0]) for row in rows}
    return inserted, emp_map


async def _seed_users(
    cur: psycopg.AsyncCursor[Any],
    users: list[dict[str, Any]],
    emp_map: dict[str, uuid.UUID],
) -> tuple[int, uuid.UUID]:
    inserted = 0
    for usr in users:
        raw_emp_code = usr.get("emp_code")
        employee_id = emp_map[str(raw_emp_code).strip()] if raw_emp_code is not None else None
        await cur.execute(
            """
            INSERT INTO ops.users (
                id, user_key, display_name, employee_id, actor_role, status
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_key) DO NOTHING
            RETURNING id
            """,
            (
                new_uuidv7(),
                str(usr["user_key"]).strip(),
                str(usr["display_name"]).strip(),
                employee_id,
                str(usr["actor_role"]).strip(),
                str(usr.get("status", "ACTIVE")).strip(),
            ),
        )
        if await cur.fetchone() is not None:
            inserted += 1

    await cur.execute("SELECT id FROM ops.users WHERE user_key = %s", (_SEED_ACTOR_USER_KEY,))
    actor_row = await cur.fetchone()
    if actor_row is None:
        raise RuntimeError(f"Seed actor user '{_SEED_ACTOR_USER_KEY}' not found in ops.users.")
    return inserted, cast(uuid.UUID, actor_row[0])


async def _seed_policies(
    cur: psycopg.AsyncCursor[Any],
    policies: list[dict[str, Any]],
    *,
    seed_dir: Path,
    actor_user_id: uuid.UUID,
    trace_id: str,
) -> tuple[int, int]:
    policies_inserted = 0
    outbox_inserted = 0
    for pol in policies:
        content_md = (seed_dir / pol["file"]).read_text(encoding="utf-8")
        version = int(pol.get("version", 1))
        doc_code = str(pol["doc_code"]).strip()
        await cur.execute(
            """
            INSERT INTO ops.policies (
                id, doc_code, latest_version, current_version,
                created_by_user_id, updated_by_user_id
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (doc_code) DO NOTHING
            RETURNING id
            """,
            (new_uuidv7(), doc_code, version, version, actor_user_id, actor_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            continue

        policy_id = cast(uuid.UUID, row[0])
        await cur.execute(
            """
            INSERT INTO ops.policy_revisions (
                id, policy_id, version, title, content_md, effective_date, created_by_user_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                new_uuidv7(),
                policy_id,
                version,
                str(pol["title"]),
                content_md,
                pol["effective_date"],
                actor_user_id,
            ),
        )
        policies_inserted += 1

        event = KnowledgeSyncEvent(
            source_type=SourceType.POLICY_DOC,
            source_key=doc_code,
            source_version=version,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash=compute_content_hash(content_md),
            trace_id=trace_id,
            payload=EventPayload(
                title=str(pol["title"]),
                body=content_md,
                metadata=EventMetadata(
                    doc_code=doc_code,
                    effective_date=str(pol["effective_date"]),
                ),
            ),
        )
        await _insert_outbox_event(cur, event)
        outbox_inserted += 1

    return policies_inserted, outbox_inserted


async def _seed_posts(
    cur: psycopg.AsyncCursor[Any],
    posts: list[dict[str, Any]],
    *,
    dept_map: dict[str, tuple[uuid.UUID, str]],
    actor_user_id: uuid.UUID,
    trace_id: str,
) -> tuple[int, int]:
    posts_inserted = 0
    outbox_inserted = 0
    for post in posts:
        post_id = uuid.UUID(str(post["id"]))
        dept_code = str(post["dept_code"]).strip().upper()
        dept_id, department_name = dept_map[dept_code]
        await cur.execute(
            """
            INSERT INTO ops.board_posts (
                id, title, content, category, department_id, version,
                created_by_user_id, updated_by_user_id
            )
            VALUES (%s, %s, %s, %s, %s, 1, %s, %s)
            ON CONFLICT (id) DO NOTHING
            RETURNING id
            """,
            (
                post_id,
                str(post["title"]),
                str(post["content"]),
                str(post["category"]),
                dept_id,
                actor_user_id,
                actor_user_id,
            ),
        )
        row = await cur.fetchone()
        if row is None:
            continue

        posts_inserted += 1
        canonical_post = format_board_post_content(
            title=str(post["title"]),
            department=department_name,
            category=str(post["category"]),
            content=str(post["content"]),
        )
        event = KnowledgeSyncEvent(
            source_type=SourceType.BOARD_POST,
            source_key=str(post_id),
            source_version=1,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash=compute_content_hash(canonical_post),
            trace_id=trace_id,
            payload=EventPayload(
                title=str(post["title"]),
                body=str(post["content"]),
                metadata=EventMetadata(
                    dept_code=dept_code,
                    department_name=department_name,
                    category=str(post["category"]),
                ),
            ),
        )
        await _insert_outbox_event(cur, event)
        outbox_inserted += 1

    return posts_inserted, outbox_inserted


async def seed_database(dsn: str, seed_dir: Path = DEFAULT_SEED_DIR) -> dict[str, int]:
    departments: list[dict[str, Any]] = json.loads((seed_dir / "departments.json").read_text(encoding="utf-8"))
    employees: list[dict[str, Any]] = json.loads((seed_dir / "employees.json").read_text(encoding="utf-8"))
    users: list[dict[str, Any]] = json.loads((seed_dir / "users.json").read_text(encoding="utf-8"))
    policies: list[dict[str, Any]] = json.loads((seed_dir / "policies.json").read_text(encoding="utf-8"))
    posts: list[dict[str, Any]] = json.loads((seed_dir / "posts.json").read_text(encoding="utf-8"))

    seed_trace_id = uuid.uuid4().hex

    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=False, prepare_threshold=None) as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        departments_inserted, dept_map = await _seed_departments(cur, departments)
        employees_inserted, emp_map = await _seed_employees(cur, employees, dept_map)
        users_inserted, actor_user_id = await _seed_users(cur, users, emp_map)
        policies_inserted, pol_outbox = await _seed_policies(
            cur,
            policies,
            seed_dir=seed_dir,
            actor_user_id=actor_user_id,
            trace_id=seed_trace_id,
        )
        posts_inserted, post_outbox = await _seed_posts(
            cur,
            posts,
            dept_map=dept_map,
            actor_user_id=actor_user_id,
            trace_id=seed_trace_id,
        )

    return {
        "departments_inserted": departments_inserted,
        "employees_inserted": employees_inserted,
        "users_inserted": users_inserted,
        "policies_inserted": policies_inserted,
        "posts_inserted": posts_inserted,
        "outbox_inserted": pol_outbox + post_outbox,
        "expected_doc_count": len(policies) + len(posts),
    }


def _evaluate_sync_payload(payload: dict[str, Any], *, expected_doc_count: int) -> bool:
    outbox_pending = int(payload.get("outbox_pending", 0))
    outbox_publishing = int(payload.get("outbox_publishing", 0))
    outbox_dlq = int(payload.get("outbox_dead_letter", 0))
    knowledge_status = str(payload.get("knowledge_status", "unavailable"))
    worker_counts = payload.get("worker_counts")
    serving_counts = payload.get("serving_counts")
    worker_dlq = int(worker_counts.get("dead_letter", 0)) if isinstance(worker_counts, dict) else 0
    worker_failed = int(worker_counts.get("failed", 0)) if isinstance(worker_counts, dict) else 0
    serving_active = int(serving_counts.get("active", 0)) if isinstance(serving_counts, dict) else 0

    if outbox_dlq > 0 or worker_dlq > 0:
        raise RuntimeError(
            f"Dead-letter detected while waiting for RAG sync: {json.dumps(payload, ensure_ascii=False)}"
        )

    return (
        outbox_pending == 0
        and outbox_publishing == 0
        and knowledge_status == "ok"
        and isinstance(worker_counts, dict)
        and worker_failed == 0
        and isinstance(serving_counts, dict)
        and serving_active >= expected_doc_count
    )


async def wait_for_sync_completion(
    *,
    api_url: str,
    expected_doc_count: int,
    timeout_sec: float = 60.0,
    poll_interval_sec: float = 1.0,
) -> dict[str, Any]:
    endpoint = f"{api_url.rstrip('/')}/api/v1/rag/sync-status"
    deadline = time.monotonic() + timeout_sec
    last_payload: dict[str, Any] = {}
    last_error: str | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=5.0)) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get(endpoint)
                if response.status_code == 200:
                    payload = cast(dict[str, Any], response.json())
                    last_payload = payload
                    last_error = None
                    if _evaluate_sync_payload(payload, expected_doc_count=expected_doc_count):
                        return payload
                else:
                    last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval_sec, remaining))

    raise TimeoutError(
        f"Timed out after {timeout_sec:.1f}s waiting for {expected_doc_count} docs to sync "
        f"(last_payload={last_payload}, last_error={last_error})."
    )


async def _run_cli(args: argparse.Namespace) -> None:
    dsn = resolve_ops_dsn(args.dsn)
    counts = await seed_database(dsn, seed_dir=args.seed_dir)
    print(f"Seed complete: {counts}")

    if args.wait:
        status_payload = await wait_for_sync_completion(
            api_url=args.api_url,
            expected_doc_count=counts["expected_doc_count"],
            timeout_sec=args.timeout,
        )
        print(f"RAG sync complete: {json.dumps(status_payload, ensure_ascii=False)}")


def main() -> None:
    default_api_url = resolve_default_api_url()
    parser = argparse.ArgumentParser(description="Idempotently seed ai-agent-ops-flow database.")
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL OPS_DB_DSN override (defaults to OPS_DB_DSN from environment/.env).",
    )
    parser.add_argument(
        "--seed-dir",
        type=Path,
        default=DEFAULT_SEED_DIR,
        help=f"Directory containing seed JSON/Markdown files (default: {DEFAULT_SEED_DIR}).",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Poll BFF GET /api/v1/rag/sync-status until all seeded docs are indexed.",
    )
    parser.add_argument(
        "--api-url",
        default=default_api_url,
        help=f"Ops API base URL used with --wait (default: {default_api_url}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Maximum seconds to wait for RAG sync completion with --wait (default: 60).",
    )
    args = parser.parse_args()
    try:
        asyncio.run(_run_cli(args))
    except (RuntimeError, TimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
