from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from app.ops.config import OpsSettings
from app.ops.observability import ObservabilityManager
from app.shared.version import APP_VERSION_SHORT
from scripts.eval.compression import run_compression_benchmark
from scripts.eval.config import (
    DEFAULT_GOLDEN_SET_PATH,
    _BenchmarkEnvSettings,
    load_golden_set,
    load_pricing_table,
    resolve_benchmark_urls,
    resolve_host_ops_dsn,
)
from scripts.eval.metrics import SlidingWindowRpmPacer
from scripts.eval.report import format_report_text
from scripts.eval.retrieval import run_retrieval_benchmark
from scripts.eval.routing import run_routing_benchmark


async def run_all_benchmarks(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    env_settings = _BenchmarkEnvSettings()
    retrieval_url, litellm_url, mcp_url = resolve_benchmark_urls(
        env_settings,
        retrieval_url_override=args.retrieval_url,
        litellm_url_override=args.litellm_url,
        mcp_url_override=args.mcp_url,
    )
    ops_dsn = resolve_host_ops_dsn(env_settings, args.ops_dsn)
    pricing_table = load_pricing_table()

    ops_settings = OpsSettings(
        app_env="local",
        ops_db_dsn=ops_dsn,
        litellm_llm_base_url=litellm_url,
        litellm_master_key=env_settings.litellm_master_key,
        llm_fast_alias=env_settings.llm_fast_alias,
        llm_main_alias=env_settings.llm_main_alias,
        retrieval_service_url=retrieval_url,
        internal_api_token=env_settings.internal_api_token,
        mcp_enabled=env_settings.mcp_enabled,
        mcp_server_url=mcp_url,
        mcp_api_token=env_settings.mcp_api_token,
        default_user_id=env_settings.default_user_id,
        max_iterations=env_settings.max_iterations,
        langfuse_public_key=env_settings.langfuse_public_key,
        langfuse_secret_key=env_settings.langfuse_secret_key,
        langfuse_base_url=env_settings.langfuse_base_url,
    )
    obs = ObservabilityManager(ops_settings)
    pacer = SlidingWindowRpmPacer(rpm_limit=args.rpm_limit)

    sections = set(args.sections or ["retrieval", "routing", "compression"])
    report: dict[str, Any] = {
        "config": {
            "retrieval_url": retrieval_url,
            "litellm_url": litellm_url,
            "mcp_url": mcp_url,
            "golden_set": str(args.golden_set),
            "langfuse_enabled": obs.enabled,
            "rpm_limit": args.rpm_limit,
            "sections": sorted(sections),
        }
    }

    gate_results: list[bool] = []
    try:
        if "retrieval" in sections:
            golden_queries = load_golden_set(Path(args.golden_set))
            ret_res = await run_retrieval_benchmark(
                retrieval_url=retrieval_url,
                internal_api_token=env_settings.internal_api_token,
                golden_queries=golden_queries,
                top_k=args.top_k,
            )
            report["retrieval"] = ret_res
            gate_results.append(bool(ret_res["gates"]["pass"]))

        if "routing" in sections:
            rt_res = await run_routing_benchmark(
                ops_settings=ops_settings,
                obs=obs,
                pricing_table=pricing_table,
                pacer=pacer,
                strict_latency_gate=args.strict_latency_gate,
            )
            report["routing"] = rt_res
            gate_results.append(bool(rt_res["gates"]["pass"]))

        if "compression" in sections:
            cp_res = await run_compression_benchmark(
                ops_settings=ops_settings,
                obs=obs,
                pricing_table=pricing_table,
                turn_delay_sec=args.turn_delay_sec,
                pacer=pacer,
                cleanup=args.cleanup,
            )
            report["compression"] = cp_res
            gate_results.append(bool(cp_res["gates"]["pass"]))
    finally:
        obs.flush()

    overall_pass = bool(gate_results) and all(gate_results)
    report["overall_pass"] = overall_pass
    return (0 if overall_pass else 1), report


def main() -> None:
    parser = argparse.ArgumentParser(
        description=f"Run the 3-pillar quantitative benchmarks for ai-agent-ops-flow {APP_VERSION_SHORT}."
    )
    parser.add_argument(
        "--golden-set",
        default=str(DEFAULT_GOLDEN_SET_PATH),
        help="Path to 5-bucket 20-query eval_golden_set.json.",
    )
    parser.add_argument("--top-k", type=int, default=5, help="Top-K retrieval depth (default: 5).")
    parser.add_argument("--retrieval-url", default=None, help="Override RETRIEVAL_SERVICE_URL.")
    parser.add_argument("--litellm-url", default=None, help="Override LITELLM_LLM_BASE_URL.")
    parser.add_argument("--mcp-url", default=None, help="Override MCP_SERVER_URL.")
    parser.add_argument("--ops-dsn", default=None, help="Override OPS_DB_DSN.")
    parser.add_argument(
        "--sections",
        nargs="+",
        choices=["retrieval", "routing", "compression"],
        default=None,
        help="Subset of benchmarks to execute (default: all three).",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        help="Optional path to save the full JSON benchmark report.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON report to stdout instead of formatted summary tables.",
    )
    parser.add_argument(
        "--turn-delay-sec",
        type=float,
        default=1.5,
        help="Inter-turn pacing delay (seconds) during the 10-turn compression benchmark (default: 1.5).",
    )
    parser.add_argument(
        "--rpm-limit",
        type=int,
        default=14,
        help="Sliding-window LLM calls/min cap applied between turns to avoid Gemini Free-Tier 15 RPM 429s (0 disables; default: 14).",
    )
    parser.add_argument(
        "--strict-latency-gate",
        action="store_true",
        help="Require avg_latency_on < avg_latency_off even when ops-fast and ops-main resolve to the same model.",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete temporary benchmark thread rows from ops.checkpoint_* and ops.chat_audit_logs after measuring.",
    )
    args = parser.parse_args()

    exit_code, report = asyncio.run(run_all_benchmarks(args))

    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report_text(report))
        if args.output_json:
            print(f"Saved JSON report to: {args.output_json}")

    raise SystemExit(exit_code)
