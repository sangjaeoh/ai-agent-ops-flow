from __future__ import annotations

from typing import Any

from app.shared.runtime.version import APP_VERSION_SHORT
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
        f"(Hit@5>=vec:{g['hybrid_hit_ge_vector']}, MRR>=vec:{g['hybrid_mrr_ge_vector']}, "
        f"Hit@5>=floor:{g['hybrid_hit_ge_floor']}, MRR>=floor:{g['hybrid_mrr_ge_floor']}, "
        f"NegAbst>=80%:{g['negative_abstention_ge_80pct']})"
    )
    return lines


def format_report_text(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "=" * 84,
        f"ai-agent-ops-flow {APP_VERSION_SHORT} Hybrid RAG Retrieval Benchmark Report",
        "=" * 84,
    ]
    if "retrieval" in report:
        lines.extend(_format_retrieval_section(report["retrieval"]))
    lines.extend(
        [
            "\n" + "=" * 84,
            f"OVERALL BENCHMARK GATE: {'PASS' if report['overall_pass'] else 'FAIL'}",
            "=" * 84,
        ]
    )
    return "\n".join(lines)
