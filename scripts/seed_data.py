from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.shared.content import compute_content_hash, format_board_post_content
from app.shared.events import (
    EventMetadata,
    EventPayload,
    KnowledgeSyncEvent,
    serialize_event_checked,
)

DEFAULT_SEED_DIR = ROOT_DIR / "data" / "seed"


class _SeedSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ops_db_dsn: str = ""
    ops_api_rw_password: str = "ops_rw_pass"
    postgres_db: str = "ops_flow"
    postgres_host_port: int = 5432
    api_host_port: int = 8000


def resolve_default_api_url() -> str:
    """환경변수 또는 `.env`의 `API_HOST_PORT`를 반영한 기본 Ops API URL을 반환한다."""
    port_env = os.environ.get("API_HOST_PORT", "").strip()
    if port_env.isdigit():
        return f"http://localhost:{port_env}"
    return f"http://localhost:{_SeedSettings().api_host_port}"


def resolve_ops_dsn(cli_dsn: str | None = None) -> str:
    """CLI 인자, 환경변수, `.env` 순으로 OPS_DB_DSN을 결정하며 호스트 포트 오버라이드를 반영한다."""
    if cli_dsn and cli_dsn.strip():
        return cli_dsn.strip()

    explicit_env = os.environ.get("OPS_DB_DSN", "").strip()
    if explicit_env:
        return explicit_env

    settings = _SeedSettings()
    in_docker = Path("/.dockerenv").exists()
    host_port_env = os.environ.get("POSTGRES_HOST_PORT", "").strip()
    host_port = int(host_port_env) if host_port_env.isdigit() else settings.postgres_host_port

    raw_dsn = settings.ops_db_dsn.strip()
    if raw_dsn:
        parsed = urlparse(raw_dsn)
        should_rewrite_host = not in_docker and parsed.hostname == "postgres"
        should_override_local_port = (
            not in_docker
            and host_port_env.isdigit()
            and parsed.hostname in ("postgres", "localhost", "127.0.0.1")
        )
        if should_rewrite_host or should_override_local_port:
            user = parsed.username or "ops_api_rw"
            password = parsed.password or settings.ops_api_rw_password
            target_host = "localhost" if parsed.hostname == "postgres" else (parsed.hostname or "localhost")
            db_path = parsed.path or f"/{settings.postgres_db}"
            return urlunparse(
                (parsed.scheme or "postgresql", f"{user}:{password}@{target_host}:{host_port}", db_path, "", "", "")
            )
        return raw_dsn

    host = "postgres" if in_docker else "localhost"
    port = 5432 if in_docker else host_port
    return f"postgresql://ops_api_rw:{settings.ops_api_rw_password}@{host}:{port}/{settings.postgres_db}"


async def seed_database(dsn: str, seed_dir: Path = DEFAULT_SEED_DIR) -> dict[str, int]:
    """직원, 사내 규정, 게시글과 초기 `ops.domain_outbox` 행을 멱등하게 적재한다."""
    employees: list[dict[str, Any]] = json.loads((seed_dir / "employees.json").read_text(encoding="utf-8"))
    policies: list[dict[str, Any]] = json.loads((seed_dir / "policies.json").read_text(encoding="utf-8"))
    posts: list[dict[str, Any]] = json.loads((seed_dir / "posts.json").read_text(encoding="utf-8"))

    counts = {
        "employees_inserted": 0,
        "policies_inserted": 0,
        "posts_inserted": 0,
        "outbox_inserted": 0,
        "expected_doc_count": len(policies) + len(posts),
    }
    seed_trace_id = uuid.uuid4().hex

    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=False, prepare_threshold=None) as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        for emp in employees:
            await cur.execute(
                """
                INSERT INTO ops.employees (
                    emp_code, name, department, role_title,
                    remaining_leave_days, monthly_expense_limit, monthly_expense_used
                )
                VALUES (
                    %(emp_code)s, %(name)s, %(department)s, %(role_title)s,
                    %(remaining_leave_days)s, %(monthly_expense_limit)s, %(monthly_expense_used)s
                )
                ON CONFLICT (emp_code) DO NOTHING
                RETURNING id
                """,
                emp,
            )
            if await cur.fetchone() is not None:
                counts["employees_inserted"] += 1

        for pol in policies:
            content_md = (seed_dir / pol["file"]).read_text(encoding="utf-8")
            version = int(pol.get("version", 1))
            await cur.execute(
                """
                INSERT INTO ops.policy_docs (
                    doc_code, title, version, content_md, effective_date, is_active
                )
                VALUES (%s, %s, %s, %s, %s, TRUE)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (
                    pol["doc_code"],
                    pol["title"],
                    version,
                    content_md,
                    pol["effective_date"],
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                policy_id = int(row[0])
                counts["policies_inserted"] += 1
                event = KnowledgeSyncEvent(
                    source_type="POLICY_DOC",
                    source_key=str(pol["doc_code"]),
                    source_record_id=policy_id,
                    source_version=version,
                    op_type="UPSERT",
                    op_rank=0,
                    content_hash=compute_content_hash(content_md),
                    trace_id=seed_trace_id,
                    payload=EventPayload(
                        title=str(pol["title"]),
                        body=content_md,
                        metadata=EventMetadata(
                            doc_code=str(pol["doc_code"]),
                            effective_date=str(pol["effective_date"]),
                        ),
                    ),
                )
                serialize_event_checked(event)
                if event.payload is None:
                    raise RuntimeError("Expected UPSERT KnowledgeSyncEvent payload to be non-null.")
                await cur.execute(
                    """
                    INSERT INTO ops.domain_outbox (
                        event_id, source_type, source_key, source_record_id, source_version,
                        op_type, routing_key, trace_id, payload_json, content_hash, status, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'PENDING', %s)
                    """,
                    (
                        event.event_id,
                        event.source_type,
                        event.source_key,
                        event.source_record_id,
                        event.source_version,
                        event.op_type,
                        event.routing_key,
                        event.trace_id,
                        json.dumps(event.payload.model_dump(mode="json"), ensure_ascii=False),
                        event.content_hash,
                        event.occurred_at,
                    ),
                )
                counts["outbox_inserted"] += 1

        for post in posts:
            await cur.execute(
                """
                INSERT INTO ops.board_posts (
                    seed_key, title, content, category, department, version, is_deleted
                )
                VALUES (%s, %s, %s, %s, %s, 1, FALSE)
                ON CONFLICT (seed_key) DO NOTHING
                RETURNING id
                """,
                (
                    post["seed_key"],
                    post["title"],
                    post["content"],
                    post["category"],
                    post["department"],
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                post_id = int(row[0])
                counts["posts_inserted"] += 1
                canonical_post = format_board_post_content(
                    title=str(post["title"]),
                    department=str(post["department"]),
                    category=str(post["category"]),
                    content=str(post["content"]),
                )
                event = KnowledgeSyncEvent(
                    source_type="BOARD_POST",
                    source_key=str(post_id),
                    source_record_id=post_id,
                    source_version=1,
                    op_type="UPSERT",
                    op_rank=0,
                    content_hash=compute_content_hash(canonical_post),
                    trace_id=seed_trace_id,
                    payload=EventPayload(
                        title=str(post["title"]),
                        body=str(post["content"]),
                        metadata=EventMetadata(
                            department=str(post["department"]),
                            category=str(post["category"]),
                            seed_key=str(post["seed_key"]),
                        ),
                    ),
                )
                serialize_event_checked(event)
                if event.payload is None:
                    raise RuntimeError("Expected UPSERT KnowledgeSyncEvent payload to be non-null.")
                await cur.execute(
                    """
                    INSERT INTO ops.domain_outbox (
                        event_id, source_type, source_key, source_record_id, source_version,
                        op_type, routing_key, trace_id, payload_json, content_hash, status, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'PENDING', %s)
                    """,
                    (
                        event.event_id,
                        event.source_type,
                        event.source_key,
                        event.source_record_id,
                        event.source_version,
                        event.op_type,
                        event.routing_key,
                        event.trace_id,
                        json.dumps(event.payload.model_dump(mode="json"), ensure_ascii=False),
                        event.content_hash,
                        event.occurred_at,
                    ),
                )
                counts["outbox_inserted"] += 1

    return counts


async def wait_for_sync_completion(
    *,
    api_url: str,
    expected_doc_count: int,
    timeout_sec: float = 60.0,
    poll_interval_sec: float = 1.0,
) -> dict[str, Any]:
    """모든 문서가 동기화될 때까지 BFF `GET /api/v1/rag/sync-status`를 폴링하고 DLQ 발생 시 즉시 실패한다."""
    endpoint = f"{api_url.rstrip('/')}/api/v1/rag/sync-status"
    deadline = time.monotonic() + timeout_sec
    last_payload: dict[str, Any] = {}
    last_error: str | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=5.0)) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get(endpoint)
                if response.status_code == 200:
                    payload = response.json()
                    last_payload = payload
                    last_error = None

                    outbox_pending = int(payload.get("outbox_pending", 0))
                    outbox_publishing = int(payload.get("outbox_publishing", 0))
                    outbox_dlq = int(payload.get("outbox_dead_letter", 0))
                    knowledge_status = str(payload.get("knowledge_status", "unavailable"))
                    worker_counts = payload.get("worker_counts")
                    worker_dlq = int(worker_counts.get("dead_letter", 0)) if isinstance(worker_counts, dict) else 0
                    worker_synced = int(worker_counts.get("synced", 0)) if isinstance(worker_counts, dict) else 0

                    if outbox_dlq > 0 or worker_dlq > 0:
                        raise RuntimeError(
                            f"Dead-letter detected while waiting for RAG sync: {json.dumps(payload, ensure_ascii=False)}"
                        )

                    if (
                        outbox_pending == 0
                        and outbox_publishing == 0
                        and knowledge_status == "ok"
                        and isinstance(worker_counts, dict)
                        and worker_synced >= expected_doc_count
                    ):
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
