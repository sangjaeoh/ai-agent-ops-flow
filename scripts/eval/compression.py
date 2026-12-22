from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, cast

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from app.ops.agent.graph import build_ops_graph
from app.ops.agent.nodes.compression import PRUNE_TRIGGER_MESSAGES
from app.ops.config import OpsSettings
from app.ops.domain.repository import insert_chat_audit_log
from app.ops.llm import ModelRouter
from app.ops.observability import ObservabilityManager
from app.ops.retrieval_client import RetrievalClient
from app.shared.database import create_langgraph_pool
from app.shared.sqlalchemy import (
    create_async_pg_engine,
    create_session_factory,
    probe_engine_startup,
)
from scripts.eval.config import COMPRESSION_10_TURN_QUERIES, ModelPricing
from scripts.eval.routing import _run_graph_single_turn


async def query_checkpoint_blob_bytes(dsn: str, thread_id: str) -> tuple[int, int]:
    """PostgreSQL `ops.checkpoint_blobs`에서 스레드의 `(stored_bytes, raw_bytes)`를 조회한다."""
    async with (
        await psycopg.AsyncConnection.connect(dsn, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT COALESCE(SUM(pg_column_size(blob)), 0) AS stored_bytes,
                   COALESCE(SUM(octet_length(blob)), 0) AS raw_bytes
            FROM ops.checkpoint_blobs
            WHERE thread_id = %(thread_id)s
            """,
            {"thread_id": thread_id},
        )
        row = await cur.fetchone()
    if row is None:
        return 0, 0
    return int(row[0]), int(row[1])


async def query_audit_log_counts(dsn: str, thread_id: str) -> dict[str, int]:
    async with (
        await psycopg.AsyncConnection.connect(dsn, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT role, COUNT(*)
            FROM ops.chat_audit_logs
            WHERE thread_id = %(thread_id)s
            GROUP BY role
            """,
            {"thread_id": thread_id},
        )
        rows = await cur.fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


async def _cleanup_eval_threads(dsn: str, thread_ids: Sequence[str]) -> None:
    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=True, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        for tid in thread_ids:
            await cur.execute("DELETE FROM ops.checkpoint_writes WHERE thread_id = %s", (tid,))
            await cur.execute("DELETE FROM ops.checkpoint_blobs WHERE thread_id = %s", (tid,))
            await cur.execute("DELETE FROM ops.checkpoints WHERE thread_id = %s", (tid,))
            await cur.execute("DELETE FROM ops.chat_audit_logs WHERE thread_id = %s", (tid,))


async def _execute_compression_turns(
    *,
    graph: Any,
    ops_session_factory: Any,
    ops_settings: OpsSettings,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    turns: Sequence[str],
    turn_delay_sec: float,
    pacer: Any | None,
    thread_id: str,
    compression_enabled: bool,
) -> dict[str, Any]:
    turn_logs: list[dict[str, Any]] = []
    for turn_no, query in enumerate(turns, start=1):
        if turn_no > 1 and turn_delay_sec > 0:
            await asyncio.sleep(turn_delay_sec)
        if pacer is not None:
            await pacer.wait_before_turn(needed_calls=4)
        turn_res = await _run_graph_single_turn(
            graph=graph,
            obs=obs,
            pricing_table=pricing_table,
            user_id=ops_settings.default_user_id,
            thread_id=thread_id,
            message=query,
            routing_enabled=True,
            compression_enabled=compression_enabled,
            max_iterations=ops_settings.max_iterations,
            span_name=f"eval_compress_{'on' if compression_enabled else 'off'}_t{turn_no}",
        )
        if pacer is not None:
            pacer.record_calls(max(1, int(turn_res["llm_calls"])))
        async with ops_session_factory() as session:
            await insert_chat_audit_log(
                session,
                thread_id=thread_id,
                turn_id=turn_res["turn_id"],
                user_id=ops_settings.default_user_id,
                role="user",
                content=query,
                route=None,
                trace_id=turn_res["trace_id"],
                sources_json=[],
                latency_ms=None,
            )
        async with ops_session_factory() as session:
            await insert_chat_audit_log(
                session,
                thread_id=thread_id,
                turn_id=turn_res["turn_id"],
                user_id=ops_settings.default_user_id,
                role="assistant",
                content=turn_res["assistant_text"],
                route=turn_res["route"],
                trace_id=turn_res["trace_id"],
                sources_json=turn_res["sources"],
                latency_ms=int(turn_res["latency_ms"]),
            )
        turn_logs.append(
            {
                "turn": turn_no,
                "route": turn_res["route"],
                "input_tokens": turn_res["input_tokens"],
                "output_tokens": turn_res["output_tokens"],
                "total_tokens": turn_res["total_tokens"],
                "latency_ms": turn_res["latency_ms"],
                "estimated_cost_usd": turn_res["estimated_cost_usd"],
            }
        )

    snap = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    vals = snap.values or {}
    stored_bytes, raw_bytes = await query_checkpoint_blob_bytes(ops_settings.ops_db_dsn, thread_id)
    audit_counts = await query_audit_log_counts(ops_settings.ops_db_dsn, thread_id)
    final_messages = vals.get("messages") or []
    final_turn_messages = vals.get("turn_messages") or []
    running_summary = str(vals.get("running_summary") or "")

    return {
        "thread_id": thread_id,
        "turns_count": len(turn_logs),
        "stored_bytes": stored_bytes,
        "raw_bytes": raw_bytes,
        "cumulative_input_tokens": sum(t["input_tokens"] for t in turn_logs),
        "cumulative_output_tokens": sum(t["output_tokens"] for t in turn_logs),
        "cumulative_total_tokens": sum(t["total_tokens"] for t in turn_logs),
        "estimated_cost_usd": round(sum(t["estimated_cost_usd"] for t in turn_logs), 8),
        "final_message_count": len(final_messages),
        "final_turn_messages_count": len(final_turn_messages),
        "running_summary_chars": len(running_summary),
        "audit_log_counts": audit_counts,
        "audit_log_total_rows": sum(audit_counts.values()),
        "turns": turn_logs,
    }


def _evaluate_compression_summary(
    on_summary: dict[str, Any],
    off_summary: dict[str, Any],
    *,
    turns_count: int,
) -> dict[str, Any]:
    expected_audit_rows = turns_count * 2
    stored_pass = on_summary["stored_bytes"] < off_summary["stored_bytes"]
    raw_pass = on_summary["raw_bytes"] < off_summary["raw_bytes"]
    input_tokens_pass = on_summary["cumulative_input_tokens"] < off_summary["cumulative_input_tokens"]
    msg_cap_pass = on_summary["final_message_count"] <= PRUNE_TRIGGER_MESSAGES
    turn_empty_pass = on_summary["final_turn_messages_count"] == 0 and off_summary["final_turn_messages_count"] == 0
    audit_preserved_pass = (
        on_summary["audit_log_total_rows"] == expected_audit_rows
        and on_summary["audit_log_counts"].get("user", 0) == turns_count
        and on_summary["audit_log_counts"].get("assistant", 0) == turns_count
        and off_summary["audit_log_total_rows"] == expected_audit_rows
        and off_summary["audit_log_counts"].get("user", 0) == turns_count
        and off_summary["audit_log_counts"].get("assistant", 0) == turns_count
    )
    stored_reduction_pct = (
        round((1.0 - on_summary["stored_bytes"] / off_summary["stored_bytes"]) * 100.0, 2)
        if off_summary["stored_bytes"] > 0
        else 0.0
    )
    raw_reduction_pct = (
        round((1.0 - on_summary["raw_bytes"] / off_summary["raw_bytes"]) * 100.0, 2)
        if off_summary["raw_bytes"] > 0
        else 0.0
    )
    input_token_reduction_pct = (
        round((1.0 - on_summary["cumulative_input_tokens"] / off_summary["cumulative_input_tokens"]) * 100.0, 2)
        if off_summary["cumulative_input_tokens"] > 0
        else 0.0
    )
    return {
        "compression_on": on_summary,
        "compression_off": off_summary,
        "stored_bytes_reduction_pct": stored_reduction_pct,
        "raw_bytes_reduction_pct": raw_reduction_pct,
        "input_tokens_reduction_pct": input_token_reduction_pct,
        "gates": {
            "stored_bytes_on_lt_off": stored_pass,
            "raw_bytes_on_lt_off": raw_pass,
            "cumulative_input_tokens_on_lt_off": input_tokens_pass,
            "final_messages_le_6": msg_cap_pass,
            "final_turn_messages_empty": turn_empty_pass,
            "audit_logs_20_rows_preserved": audit_preserved_pass,
            "pass": (
                stored_pass
                and raw_pass
                and input_tokens_pass
                and msg_cap_pass
                and turn_empty_pass
                and audit_preserved_pass
            ),
        },
    }


async def run_compression_benchmark(
    *,
    ops_settings: OpsSettings,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    turns: Sequence[str] = COMPRESSION_10_TURN_QUERIES,
    turn_delay_sec: float = 1.5,
    pacer: Any | None = None,
    cleanup: bool = False,
) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:8]
    thread_on = f"eval-compress-on-{run_id}"
    thread_off = f"eval-compress-off-{run_id}"

    ops_engine = create_async_pg_engine(ops_settings.ops_db_dsn, pool_size=2, max_overflow=2)
    ops_session_factory = create_session_factory(ops_engine)
    lg_pool = create_langgraph_pool(ops_settings.ops_db_dsn, min_size=1, max_size=4)
    dict_pool = cast(AsyncConnectionPool[AsyncConnection[dict[str, Any]]], lg_pool)
    router = ModelRouter(ops_settings)
    retrieval_client = RetrievalClient(
        base_url=ops_settings.retrieval_service_url,
        internal_api_token=ops_settings.internal_api_token,
    )

    store: AsyncPostgresStore | None = None
    try:
        await probe_engine_startup(ops_engine, timeout_sec=5.0)
        await lg_pool.open(wait=True)
        store = AsyncPostgresStore(dict_pool)
        saver = AsyncPostgresSaver(dict_pool)
        graph = build_ops_graph(
            router,
            retrieval_client=retrieval_client,
            checkpointer=saver,
            store=store,
        )

        on_summary = await _execute_compression_turns(
            graph=graph,
            ops_session_factory=ops_session_factory,
            ops_settings=ops_settings,
            obs=obs,
            pricing_table=pricing_table,
            turns=turns,
            turn_delay_sec=turn_delay_sec,
            pacer=pacer,
            thread_id=thread_on,
            compression_enabled=True,
        )
        if turn_delay_sec > 0:
            await asyncio.sleep(turn_delay_sec)
        off_summary = await _execute_compression_turns(
            graph=graph,
            ops_session_factory=ops_session_factory,
            ops_settings=ops_settings,
            obs=obs,
            pricing_table=pricing_table,
            turns=turns,
            turn_delay_sec=turn_delay_sec,
            pacer=pacer,
            thread_id=thread_off,
            compression_enabled=False,
        )
        return _evaluate_compression_summary(on_summary, off_summary, turns_count=len(turns))
    finally:
        if cleanup:
            with suppress(Exception):
                await _cleanup_eval_threads(ops_settings.ops_db_dsn, [thread_on, thread_off])
        store_task = getattr(store, "_task", None)
        if isinstance(store_task, asyncio.Task) and not store_task.done():
            store_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await store_task
        await retrieval_client.aclose()
        await router.aclose()
        await lg_pool.close()
        await ops_engine.dispose()
