from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage

from app.ops.agent.graph import build_ops_graph, extract_streamable_text
from app.ops.agent.state import AgentContext
from app.ops.chat.sse import compute_recursion_limit
from app.ops.config import OpsSettings
from app.ops.llm import ModelRouter
from app.ops.mcp_client import McpClient
from app.ops.observability import ObservabilityManager
from app.ops.retrieval_client import RetrievalClient
from scripts.eval.config import SIMPLE_ROUTING_QUERIES, ModelPricing
from scripts.eval.metrics import TokenUsageCollectorCallback


async def _run_graph_single_turn(
    *,
    graph: Any,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    user_id: str,
    thread_id: str,
    message: str,
    routing_enabled: bool,
    compression_enabled: bool,
    max_iterations: int,
    span_name: str,
) -> dict[str, Any]:
    trace_id = obs.create_trace_id()
    turn_id = str(uuid.uuid4())
    collector = TokenUsageCollectorCallback(pricing_table=pricing_table)
    callbacks: list[Any] = [collector]
    lf_cb = obs.create_callback_handler()
    if lf_cb is not None:
        callbacks.append(lf_cb)

    run_config: dict[str, Any] = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": compute_recursion_limit(max_iterations),
        "callbacks": callbacks,
        "metadata": {
            "user_id": user_id,
            "thread_id": thread_id,
            "trace_id": trace_id,
        },
    }
    context = AgentContext(
        user_id=user_id,
        thread_id=thread_id,
        turn_id=turn_id,
        trace_id=trace_id,
        routing_enabled=routing_enabled,
        compression_enabled=compression_enabled,
        max_iterations=max_iterations,
    )

    started = time.perf_counter()
    with obs.trace_span(
        trace_id=trace_id,
        name=span_name,
        user_id=user_id,
        session_id=thread_id,
        metadata={
            "benchmark": True,
            "routing_enabled": routing_enabled,
            "compression_enabled": compression_enabled,
        },
    ):
        final_state = await graph.ainvoke(
            {"messages": [HumanMessage(content=message)]},
            config=run_config,
            context=context,
        )
    latency_ms = (time.perf_counter() - started) * 1000.0

    messages = final_state.get("messages") or []
    assistant_text = ""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            assistant_text = extract_streamable_text(msg)
            break

    return {
        "turn_id": turn_id,
        "trace_id": trace_id,
        "route": str(final_state.get("route") or "ops_query"),
        "stop_reason": str(final_state.get("stop_reason") or "completed"),
        "iterations": int(final_state.get("iteration_count") or 0),
        "sources": list(final_state.get("sources") or []),
        "assistant_text": assistant_text,
        "latency_ms": round(latency_ms, 2),
        "llm_calls": len(collector.calls),
        "models_used": sorted({c.model_name for c in collector.calls}),
        "input_tokens": collector.total_input_tokens,
        "output_tokens": collector.total_output_tokens,
        "total_tokens": collector.total_tokens,
        "estimated_cost_usd": collector.total_cost_usd,
    }


def _dominant_resolved_model(summary: dict[str, Any]) -> str | None:
    counts: Counter[str] = Counter()
    for run in summary.get("runs") or []:
        for model in run.get("models_used") or []:
            cleaned = str(model).strip()
            if cleaned:
                counts[cleaned] += 1
    if counts:
        return counts.most_common(1)[0][0]
    models = [str(m).strip() for m in (summary.get("models_used") or []) if str(m).strip()]
    return models[0] if models else None


def evaluate_routing_gates(
    on_summary: dict[str, Any],
    off_summary: dict[str, Any],
    *,
    strict_latency_gate: bool = False,
) -> dict[str, Any]:
    """2단계 의도 라우팅 게이트를 평가한다.

    - `all_simple_routed`, `total_tokens_on_lt_off`, `token_cost_on_lt_off`는 항상 필수 기준이다.
    - `ops-fast`와 `ops-main`이 서로 다른 실제 모델로 해석되거나 `--strict-latency-gate`가 켜진 경우,
      또는 모델 귀속 정보가 누락(`unknown`)된 경우에는 `avg_latency_on_lt_off`도 필수로 검증한다.
    - 두 별칭이 의도적으로 같은 실제 모델을 가리키면 `avg_latency_on_lt_off=False`를 통과로 위장하지 않고
      `informational_same_model` 모드로 기록한다.
    """
    on_models = {str(m).strip() for m in (on_summary.get("models_used") or []) if str(m).strip()}
    off_models = {str(m).strip() for m in (off_summary.get("models_used") or []) if str(m).strip()}

    if not on_models or not off_models or "unknown" in on_models or "unknown" in off_models:
        same_underlying_model = False
    elif on_models == off_models:
        same_underlying_model = True
    else:
        dom_on = _dominant_resolved_model(on_summary)
        dom_off = _dominant_resolved_model(off_summary)
        same_underlying_model = bool(dom_on and dom_on == dom_off and dom_on != "unknown")

    queries_count = int(on_summary.get("queries_count") or 0)
    simple_routed_count = int(on_summary.get("simple_routed_count") or 0)
    all_simple_routed = queries_count > 0 and simple_routed_count == queries_count
    latency_pass = float(on_summary["avg_latency_ms"]) < float(off_summary["avg_latency_ms"])
    cost_pass = float(on_summary["estimated_cost_usd"]) < float(off_summary["estimated_cost_usd"])
    tokens_pass = int(on_summary["total_tokens"]) < int(off_summary["total_tokens"])

    latency_gate_mode: Literal["required", "informational_same_model"] = (
        "required" if (strict_latency_gate or not same_underlying_model) else "informational_same_model"
    )
    latency_gate_satisfied = latency_pass if latency_gate_mode == "required" else True

    return {
        "same_underlying_model": same_underlying_model,
        "latency_gate_mode": latency_gate_mode,
        "all_simple_routed": all_simple_routed,
        "avg_latency_on_lt_off": latency_pass,
        "total_tokens_on_lt_off": tokens_pass,
        "token_cost_on_lt_off": cost_pass,
        "pass": all_simple_routed and tokens_pass and cost_pass and latency_gate_satisfied,
    }


def _summarize_routing_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    n = max(1, len(runs))
    avg_latency = sum(r["latency_ms"] for r in runs) / n
    total_in = sum(r["input_tokens"] for r in runs)
    total_out = sum(r["output_tokens"] for r in runs)
    total_tok = sum(r["total_tokens"] for r in runs)
    total_cost = round(sum(r["estimated_cost_usd"] for r in runs), 8)
    simple_count = sum(1 for r in runs if r["route"] == "simple")
    return {
        "queries_count": len(runs),
        "simple_routed_count": simple_count,
        "avg_latency_ms": round(avg_latency, 2),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_tokens": total_tok,
        "estimated_cost_usd": total_cost,
        "models_used": sorted({m for r in runs for m in r["models_used"]}),
        "runs": runs,
    }


async def run_routing_benchmark(
    *,
    ops_settings: OpsSettings,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    queries: Sequence[str] = SIMPLE_ROUTING_QUERIES,
    pacer: Any | None = None,
    strict_latency_gate: bool = False,
) -> dict[str, Any]:
    router = ModelRouter(ops_settings)
    retrieval_client = RetrievalClient(
        base_url=ops_settings.retrieval_service_url,
        internal_api_token=ops_settings.internal_api_token,
    )
    mcp_client = McpClient(
        server_url=ops_settings.mcp_server_url,
        api_token=ops_settings.mcp_api_token,
        enabled=ops_settings.mcp_enabled,
    )
    try:
        if mcp_client.enabled:
            await mcp_client.load_tools()
        graph = build_ops_graph(
            router,
            retrieval_client=retrieval_client,
            mcp_client=mcp_client,
        )

        # 첫 변형 측정이 콜드 TCP 연결 지연에 왜곡되지 않도록 가벼운 호출로 TLS·커넥션 풀을 예열한다.
        if pacer is not None:
            await pacer.wait_before_turn(needed_calls=1)
        with suppress(Exception):
            await router.get_fast_model().ainvoke([HumanMessage(content="OK")])
            if pacer is not None:
                pacer.record_calls(1)

        on_runs: list[dict[str, Any]] = []
        off_runs: list[dict[str, Any]] = []

        # 시간대별 API 지터 편향을 줄이기 위해 질의마다 ON·OFF를 번갈아 실행한다.
        for idx, query in enumerate(queries, start=1):
            run_tag = uuid.uuid4().hex[:8]
            for routing_enabled, target_runs, span_prefix in (
                (False, off_runs, "eval_routing_off"),
                (True, on_runs, "eval_routing_on"),
            ):
                if pacer is not None:
                    await pacer.wait_before_turn(needed_calls=2)
                res = await _run_graph_single_turn(
                    graph=graph,
                    obs=obs,
                    pricing_table=pricing_table,
                    user_id=ops_settings.default_user_id,
                    thread_id=f"eval-route-{'on' if routing_enabled else 'off'}-{idx}-{run_tag}",
                    message=query,
                    routing_enabled=routing_enabled,
                    compression_enabled=False,
                    max_iterations=ops_settings.max_iterations,
                    span_name=span_prefix,
                )
                if pacer is not None:
                    pacer.record_calls(max(1, int(res["llm_calls"])))
                target_runs.append({"query": query, **res})

        on_summary = _summarize_routing_runs(on_runs)
        off_summary = _summarize_routing_runs(off_runs)
        gates = evaluate_routing_gates(
            on_summary,
            off_summary,
            strict_latency_gate=strict_latency_gate,
        )
        latency_reduction_pct = (
            round((1.0 - on_summary["avg_latency_ms"] / off_summary["avg_latency_ms"]) * 100.0, 2)
            if off_summary["avg_latency_ms"] > 0
            else 0.0
        )
        cost_reduction_pct = (
            round((1.0 - on_summary["estimated_cost_usd"] / off_summary["estimated_cost_usd"]) * 100.0, 2)
            if off_summary["estimated_cost_usd"] > 0
            else 0.0
        )

        return {
            "routing_on": on_summary,
            "routing_off": off_summary,
            "same_underlying_model": bool(gates["same_underlying_model"]),
            "latency_gate_mode": gates["latency_gate_mode"],
            "latency_reduction_pct": latency_reduction_pct,
            "cost_reduction_pct": cost_reduction_pct,
            "gates": gates,
        }
    finally:
        await mcp_client.aclose()
        await retrieval_client.aclose()
        await router.aclose()
