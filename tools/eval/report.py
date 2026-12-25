from __future__ import annotations

from typing import Any

from shared.runtime.version import APP_VERSION_SHORT
from tools.eval.config import REQUIRED_BUCKETS, SEARCH_MODES


def _format_doc_list(keys: list[str], doc_titles: dict[str, str]) -> str:
    if not keys:
        return "(none)"
    parts: list[str] = []
    for key in keys:
        title = doc_titles.get(key, "").strip()
        parts.append(f"{key} ({title})" if title else key)
    return ", ".join(parts)


def _format_failed_queries_section(ret: dict[str, Any]) -> list[str]:
    hybrid_queries = ret["modes"]["hybrid_rerank"].get("queries") or []
    failed: list[dict[str, Any]] = []
    for row in hybrid_queries:
        if row.get("bucket") == "negative_unanswerable":
            if not row.get("abstention_pass", False):
                failed.append(row)
        elif float(row.get("hit_at_5", 0.0)) < 1.0:
            failed.append(row)

    if not failed:
        return ["\n  Failed Queries (hybrid_rerank): none"]

    lines = ["\n  Failed Queries (hybrid_rerank — Hit@5 miss or negative false positive):"]
    for row in failed:
        raw_titles = row.get("doc_titles")
        doc_titles: dict[str, str] = (
            {str(k): str(v) for k, v in raw_titles.items()} if isinstance(raw_titles, dict) else {}
        )
        expected_str = _format_doc_list(list(row.get("expected_doc_keys") or []), doc_titles)
        retrieved_str = _format_doc_list(list(row.get("retrieved_doc_keys") or []), doc_titles)
        lines.append(f"    - {row['id']} [{row['bucket']}] expected=[{expected_str}] | retrieved=[{retrieved_str}]")
    return lines


def _format_retrieval_section(ret: dict[str, Any]) -> list[str]:
    query_count = ret.get("golden_set_size") or len(ret["modes"]["hybrid_rerank"].get("queries") or [])
    header_suffix = (
        f" ({query_count}-Query {len(REQUIRED_BUCKETS)}-Bucket Golden Set)"
        if query_count
        else f" ({len(REQUIRED_BUCKETS)}-Bucket Golden Set)"
    )
    lines = [
        f"\nHybrid RAG 3-Mode Retrieval Comparison{header_suffix}",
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
    lines.extend(_format_failed_queries_section(ret))
    g = ret["gates"]
    lines.append(
        f"\n  Gate => {'PASS' if g['pass'] else 'FAIL'} "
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
    lines.extend(_format_retrieval_section(report["retrieval"]))
    lines.extend(
        [
            "\n" + "=" * 84,
            f"OVERALL BENCHMARK GATE: {'PASS' if report['overall_pass'] else 'FAIL'}",
            "=" * 84,
        ]
    )
    return "\n".join(lines)
