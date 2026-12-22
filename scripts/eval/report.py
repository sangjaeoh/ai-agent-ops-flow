from __future__ import annotations

from typing import Any

from app.shared.version import APP_VERSION_SHORT
from scripts.eval.config import REQUIRED_BUCKETS, SEARCH_MODES


def _format_retrieval_section(ret: dict[str, Any]) -> list[str]:
    lines = [
        "\n[1] Hybrid RAG 3-Mode Retrieval Comparison (20-Query 5-Bucket Golden Set)",
        "-" * 84,
        f"{'Mode':<16} {'Hit@5':>8} {'MRR':>8} {'Neg.Abst':>10} {'MultiDocAll':>12} {'AvgLat(ms)':>12}",
        "-" * 84,
    ]
    for mode in SEARCH_MODES:
        m = ret["modes"][mode]
        lines.append(
            f"{mode:<16} {m['hit_at_5']:>8.4f} {m['mrr']:>8.4f} "
            f"{m['negative_abstention'] * 100:>9.1f}% {m['multi_doc_all_hit_at_5']:>12.4f} "
            f"{m['avg_latency_ms']:>12.1f}"
        )
    lines.append("\n  Per-Bucket Breakdown (hybrid_rerank vs vector vs lexical):")
    for bucket in REQUIRED_BUCKETS:
        h_b = ret["modes"]["hybrid_rerank"]["by_bucket"][bucket]
        v_b = ret["modes"]["vector"]["by_bucket"][bucket]
        l_b = ret["modes"]["lexical"]["by_bucket"][bucket]
        if bucket == "negative_unanswerable":
            lines.append(
                f"    - {bucket:<22} | hybrid={h_b['negative_abstention'] * 100:5.1f}% "
                f"| vector={v_b['negative_abstention'] * 100:5.1f}% "
                f"| lexical={l_b['negative_abstention'] * 100:5.1f}%"
            )
        else:
            lines.append(
                f"    - {bucket:<22} | hybrid Hit@5={h_b['hit_at_5']:.2f} MRR={h_b['mrr']:.3f} "
                f"| vector Hit@5={v_b['hit_at_5']:.2f} MRR={v_b['mrr']:.3f} "
                f"| lexical Hit@5={l_b['hit_at_5']:.2f} MRR={l_b['mrr']:.3f}"
            )
    g = ret["gates"]
    lines.append(
        f"  Gate => {'PASS' if g['pass'] else 'FAIL'} "
        f"(Hit@5>={g['hybrid_hit_ge_vector']}, MRR>={g['hybrid_mrr_ge_vector']}, "
        f"NegAbst>=80%:{g['negative_abstention_ge_80pct']})"
    )
    return lines


def _format_routing_section(rt: dict[str, Any]) -> list[str]:
    on_s = rt["routing_on"]
    off_s = rt["routing_off"]
    lines = [
        "\n[2] 2-Tier Intent Routing ON vs OFF (Simple Queries)",
        "-" * 84,
        f"{'Variant':<16} {'AvgLat(ms)':>12} {'InTokens':>10} {'OutTokens':>10} {'TotalTok':>10} {'EstCost($)':>12}",
        "-" * 84,
        (
            f"{'routing=ON':<16} {on_s['avg_latency_ms']:>12.1f} {on_s['total_input_tokens']:>10d} "
            f"{on_s['total_output_tokens']:>10d} {on_s['total_tokens']:>10d} {on_s['estimated_cost_usd']:>12.6f}"
        ),
        (
            f"{'routing=OFF':<16} {off_s['avg_latency_ms']:>12.1f} {off_s['total_input_tokens']:>10d} "
            f"{off_s['total_output_tokens']:>10d} {off_s['total_tokens']:>10d} {off_s['estimated_cost_usd']:>12.6f}"
        ),
        f"  Savings => Latency: {rt['latency_reduction_pct']:+.2f}%, Cost: {rt['cost_reduction_pct']:+.2f}%",
    ]
    g = rt["gates"]
    latency_mode = str(g.get("latency_gate_mode") or rt.get("latency_gate_mode") or "required")
    if latency_mode == "informational_same_model":
        models_str = ", ".join(on_s.get("models_used") or [])
        lines.append(
            f"  Note => ops-fast and ops-main share the same primary model ({models_str}); "
            "latency is recorded as informational_same_model while routing accuracy, tokens, and cost remain gated."
        )
        latency_label = f"Latency ON<OFF:{g['avg_latency_on_lt_off']} [INFO/SKIP:same_model]"
    else:
        latency_label = f"Latency ON<OFF:{g['avg_latency_on_lt_off']}"
    lines.append(
        f"  Gate => {'PASS' if g['pass'] else 'FAIL'} "
        f"(SimpleRouted:{g.get('all_simple_routed', True)}, {latency_label}, "
        f"Tokens ON<OFF:{g['total_tokens_on_lt_off']}, Cost ON<OFF:{g['token_cost_on_lt_off']})"
    )
    return lines


def _format_compression_section(cp: dict[str, Any]) -> list[str]:
    on_c = cp["compression_on"]
    off_c = cp["compression_off"]
    g = cp["gates"]
    return [
        "\n[3] 10-Turn State Compression ON vs OFF (PostgreSQL ops.checkpoint_blobs)",
        "-" * 84,
        f"{'Variant':<16} {'Stored(B)':>11} {'Raw(B)':>11} {'InTokens':>10} {'Msgs':>6} {'TurnMsg':>8} {'AuditRows':>10}",
        "-" * 84,
        (
            f"{'compress=ON':<16} {on_c['stored_bytes']:>11d} {on_c['raw_bytes']:>11d} "
            f"{on_c['cumulative_input_tokens']:>10d} {on_c['final_message_count']:>6d} "
            f"{on_c['final_turn_messages_count']:>8d} {on_c['audit_log_total_rows']:>10d}"
        ),
        (
            f"{'compress=OFF':<16} {off_c['stored_bytes']:>11d} {off_c['raw_bytes']:>11d} "
            f"{off_c['cumulative_input_tokens']:>10d} {off_c['final_message_count']:>6d} "
            f"{off_c['final_turn_messages_count']:>8d} {off_c['audit_log_total_rows']:>10d}"
        ),
        (
            f"  Savings => stored_bytes: {cp['stored_bytes_reduction_pct']:+.2f}%, "
            f"raw_bytes: {cp['raw_bytes_reduction_pct']:+.2f}%, "
            f"cum_input_tokens: {cp['input_tokens_reduction_pct']:+.2f}%"
        ),
        (
            f"  Gate => {'PASS' if g['pass'] else 'FAIL'} "
            f"(stored<:{g['stored_bytes_on_lt_off']}, raw<:{g['raw_bytes_on_lt_off']}, "
            f"in_tok<:{g['cumulative_input_tokens_on_lt_off']}, msgs<=6:{g['final_messages_le_6']}, "
            f"turn_empty:{g['final_turn_messages_empty']}, audit20:{g['audit_logs_20_rows_preserved']})"
        ),
    ]


def format_report_text(report: dict[str, Any]) -> str:
    """3개 축 벤치마크 리포트를 표와 Pass/Fail 요약 텍스트로 포맷한다."""
    lines: list[str] = [
        "=" * 84,
        f"ai-agent-ops-flow {APP_VERSION_SHORT} Quantitative Benchmark Report",
        "=" * 84,
    ]
    if "retrieval" in report:
        lines.extend(_format_retrieval_section(report["retrieval"]))
    if "routing" in report:
        lines.extend(_format_routing_section(report["routing"]))
    if "compression" in report:
        lines.extend(_format_compression_section(report["compression"]))
    lines.extend(
        [
            "\n" + "=" * 84,
            f"OVERALL BENCHMARK GATE: {'PASS' if report['overall_pass'] else 'FAIL'}",
            "=" * 84,
        ]
    )
    return "\n".join(lines)
