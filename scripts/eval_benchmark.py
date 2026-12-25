from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts._common import ROOT_DIR, ensure_root_on_sys_path

ensure_root_on_sys_path()

from scripts.eval.config import (
    DEFAULT_GOLDEN_SET_PATH,
    DEFAULT_SEED_POSTS_PATH,
    HYBRID_HIT_AT_5_MIN_RATE,
    HYBRID_MRR_MIN_RATE,
    NEGATIVE_ABSTENTION_MIN_RATE,
    REQUIRED_BUCKETS,
    SEARCH_MODES,
    GoldenQuery,
    _BenchmarkEnvSettings,
    load_golden_set,
    load_post_alias_maps,
    resolve_retrieval_url,
    validate_golden_set_aliases,
)
from scripts.eval.metrics import (
    compute_all_expected_hit_at_k,
    compute_hit_at_k,
    compute_mrr,
    compute_negative_abstention_rate,
    is_abstained_response,
    normalize_doc_key,
    to_display_doc_key,
    to_scoring_doc_key,
)
from scripts.eval.report import format_report_text
from scripts.eval.retrieval import (
    evaluate_retrieval_gates,
    run_retrieval_benchmark,
    summarize_retrieval_mode,
)
from scripts.eval.runner import main, run_retrieval_benchmarks

__all__ = [
    "DEFAULT_GOLDEN_SET_PATH",
    "DEFAULT_SEED_POSTS_PATH",
    "HYBRID_HIT_AT_5_MIN_RATE",
    "HYBRID_MRR_MIN_RATE",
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
    "load_post_alias_maps",
    "main",
    "normalize_doc_key",
    "resolve_retrieval_url",
    "run_retrieval_benchmark",
    "run_retrieval_benchmarks",
    "summarize_retrieval_mode",
    "to_display_doc_key",
    "to_scoring_doc_key",
    "validate_golden_set_aliases",
]

if __name__ == "__main__":
    main()
