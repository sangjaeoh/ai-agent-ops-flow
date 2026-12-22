"""`scripts.eval` 패키지 심볼을 재노출하는 Hybrid RAG 정량 검색 벤치마크 CLI 진입점."""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts._common import ROOT_DIR, ensure_root_on_sys_path

ensure_root_on_sys_path()

from scripts.eval import (
    DEFAULT_GOLDEN_SET_PATH,
    NEGATIVE_ABSTENTION_MIN_RATE,
    REQUIRED_BUCKETS,
    SEARCH_MODES,
    GoldenQuery,
    _BenchmarkEnvSettings,
    compute_all_expected_hit_at_k,
    compute_hit_at_k,
    compute_mrr,
    compute_negative_abstention_rate,
    evaluate_retrieval_gates,
    format_report_text,
    is_abstained_response,
    load_golden_set,
    main,
    normalize_doc_key,
    resolve_retrieval_url,
    run_retrieval_benchmark,
    run_retrieval_benchmarks,
    summarize_retrieval_mode,
)

__all__ = [
    "DEFAULT_GOLDEN_SET_PATH",
    "NEGATIVE_ABSTENTION_MIN_RATE",
    "REQUIRED_BUCKETS",
    "ROOT_DIR",
    "SEARCH_MODES",
    "GoldenQuery",
    "_BenchmarkEnvSettings",
    "compute_all_expected_hit_at_k",
    "compute_hit_at_k",
    "compute_mrr",
    "compute_negative_abstention_rate",
    "evaluate_retrieval_gates",
    "format_report_text",
    "is_abstained_response",
    "load_golden_set",
    "main",
    "normalize_doc_key",
    "resolve_retrieval_url",
    "run_retrieval_benchmark",
    "run_retrieval_benchmarks",
    "summarize_retrieval_mode",
]

if __name__ == "__main__":
    main()
