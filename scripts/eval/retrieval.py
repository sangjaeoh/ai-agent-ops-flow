from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from app.ops.api.infra.retrieval_client import RetrievalClient
from app.shared.contracts.retrieval import SearchResponse
from scripts.eval.config import (
    HYBRID_HIT_AT_5_MIN_RATE,
    HYBRID_MRR_MIN_RATE,
    NEGATIVE_ABSTENTION_MIN_RATE,
    REQUIRED_BUCKETS,
    SEARCH_MODES,
    GoldenQuery,
)
from scripts.eval.metrics import (
    compute_all_expected_hit_at_k,
    compute_hit_at_k,
    compute_mrr,
    compute_negative_abstention_rate,
    is_abstained_response,
    normalize_doc_key,
)


def summarize_retrieval_mode(
    mode: Any,
    golden_queries: Sequence[GoldenQuery],
    responses_by_id: dict[str, SearchResponse],
    latencies_ms_by_id: dict[str, float],
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    positive_hits: list[float] = []
    positive_mrrs: list[float] = []
    negative_responses: list[SearchResponse] = []
    multi_doc_all_hits: list[float] = []
    bucket_rows: dict[str, list[dict[str, Any]]] = {b: [] for b in REQUIRED_BUCKETS}
    per_query_details: list[dict[str, Any]] = []

    for q in golden_queries:
        resp = responses_by_id[q.id]
        retrieved_keys = [normalize_doc_key(item) for item in resp.items[:top_k]]
        abstained = is_abstained_response(resp)
        latency_ms = round(float(latencies_ms_by_id.get(q.id, 0.0)), 2)

        detail: dict[str, Any] = {
            "id": q.id,
            "bucket": q.bucket,
            "expected_doc_keys": list(q.expected_doc_keys),
            "retrieved_doc_keys": retrieved_keys,
            "abstained": abstained,
            "signal": resp.signal,
            "latency_ms": latency_ms,
        }
        if q.bucket == "negative_unanswerable":
            negative_responses.append(resp)
            detail["abstention_pass"] = abstained
        else:
            hit = compute_hit_at_k(retrieved_keys, q.expected_doc_keys, k=top_k)
            mrr = compute_mrr(retrieved_keys, q.expected_doc_keys)
            positive_hits.append(hit)
            positive_mrrs.append(mrr)
            detail["hit_at_5"] = hit
            detail["mrr"] = round(mrr, 4)
            if q.bucket == "multi_doc_cross":
                all_hit = compute_all_expected_hit_at_k(retrieved_keys, q.expected_doc_keys, k=top_k)
                multi_doc_all_hits.append(all_hit)
                detail["all_expected_hit_at_5"] = all_hit

        bucket_rows[q.bucket].append(detail)
        per_query_details.append(detail)

    hit_at_5 = (sum(positive_hits) / len(positive_hits)) if positive_hits else 0.0
    mrr_val = (sum(positive_mrrs) / len(positive_mrrs)) if positive_mrrs else 0.0
    neg_abs = compute_negative_abstention_rate(negative_responses)
    all_latencies = [float(latencies_ms_by_id.get(q.id, 0.0)) for q in golden_queries]
    avg_latency_ms = (sum(all_latencies) / len(all_latencies)) if all_latencies else 0.0

    by_bucket: dict[str, dict[str, Any]] = {}
    for bucket, rows in bucket_rows.items():
        if bucket == "negative_unanswerable":
            abstained_n = sum(1 for r in rows if r.get("abstention_pass"))
            by_bucket[bucket] = {
                "count": len(rows),
                "abstained_count": abstained_n,
                "negative_abstention": round(abstained_n / len(rows), 4) if rows else 0.0,
            }
        else:
            b_hit = sum(float(r.get("hit_at_5", 0.0)) for r in rows) / len(rows) if rows else 0.0
            b_mrr = sum(float(r.get("mrr", 0.0)) for r in rows) / len(rows) if rows else 0.0
            summary_entry: dict[str, Any] = {
                "count": len(rows),
                "hit_at_5": round(b_hit, 4),
                "mrr": round(b_mrr, 4),
            }
            if bucket == "multi_doc_cross":
                b_all = sum(float(r.get("all_expected_hit_at_5", 0.0)) for r in rows) / len(rows) if rows else 0.0
                summary_entry["all_expected_hit_at_5"] = round(b_all, 4)
            by_bucket[bucket] = summary_entry

    return {
        "mode": mode,
        "positive_count": len(positive_hits),
        "negative_count": len(negative_responses),
        "hit_at_5": round(hit_at_5, 4),
        "mrr": round(mrr_val, 4),
        "negative_abstention": round(neg_abs, 4),
        "negative_abstained_count": sum(1 for r in negative_responses if is_abstained_response(r)),
        "multi_doc_all_hit_at_5": round(
            (sum(multi_doc_all_hits) / len(multi_doc_all_hits)) if multi_doc_all_hits else 0.0,
            4,
        ),
        "avg_latency_ms": round(avg_latency_ms, 2),
        "by_bucket": by_bucket,
        "queries": per_query_details,
    }


def evaluate_retrieval_gates(mode_summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    vec = mode_summaries["vector"]
    hyb = mode_summaries["hybrid_rerank"]
    hyb_hit = float(hyb["hit_at_5"])
    hyb_mrr = float(hyb["mrr"])
    hit_pass = hyb_hit >= float(vec["hit_at_5"])
    mrr_pass = hyb_mrr >= float(vec["mrr"])
    hit_floor_pass = hyb_hit >= HYBRID_HIT_AT_5_MIN_RATE
    mrr_floor_pass = hyb_mrr >= HYBRID_MRR_MIN_RATE
    neg_pass = float(hyb["negative_abstention"]) >= NEGATIVE_ABSTENTION_MIN_RATE
    return {
        "hybrid_hit_ge_vector": hit_pass,
        "hybrid_mrr_ge_vector": mrr_pass,
        "hybrid_hit_ge_floor": hit_floor_pass,
        "hybrid_mrr_ge_floor": mrr_floor_pass,
        "negative_abstention_ge_80pct": neg_pass,
        "pass": hit_pass and mrr_pass and hit_floor_pass and mrr_floor_pass and neg_pass,
    }


async def run_retrieval_benchmark(
    *,
    retrieval_url: str,
    internal_api_token: str,
    golden_queries: Sequence[GoldenQuery],
    top_k: int = 5,
) -> dict[str, Any]:
    client = RetrievalClient(
        base_url=retrieval_url,
        internal_api_token=internal_api_token,
        connect_timeout_sec=3.0,
        read_timeout_sec=20.0,
    )
    try:
        mode_summaries: dict[str, dict[str, Any]] = {}
        for mode in SEARCH_MODES:
            responses_by_id: dict[str, SearchResponse] = {}
            latencies_ms_by_id: dict[str, float] = {}
            for q in golden_queries:
                t0 = time.perf_counter()
                resp = await client.search(q.query, top_k=top_k, mode=mode)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                responses_by_id[q.id] = resp
                latencies_ms_by_id[q.id] = elapsed_ms

            mode_summaries[mode] = summarize_retrieval_mode(
                mode,
                golden_queries,
                responses_by_id,
                latencies_ms_by_id,
                top_k=top_k,
            )

        gates = evaluate_retrieval_gates(mode_summaries)
        return {
            "golden_set_size": len(golden_queries),
            "top_k": top_k,
            "modes": mode_summaries,
            "gates": gates,
        }
    finally:
        await client.aclose()
