from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from app.shared.contracts.enums import RetrievalSignal, SearchMode, SourceType
from app.shared.contracts.retrieval import SearchItem, SearchResponse
from scripts.eval_benchmark import (
    DEFAULT_GOLDEN_SET_PATH,
    HYBRID_HIT_AT_5_MIN_RATE,
    HYBRID_MRR_MIN_RATE,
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

ROOT_DIR = Path(__file__).resolve().parents[2]
SEED_DIR = ROOT_DIR / "data" / "seed"


def _make_item(doc_key: str) -> SearchItem:
    is_pol = doc_key.startswith("policy:")
    key = doc_key.split(":", 1)[1]
    return SearchItem(
        source_id=f"{doc_key}:v1#c0",
        doc_key=doc_key if is_pol else "post:999",
        source_type=SourceType.POLICY_DOC if is_pol else SourceType.BOARD_POST,
        source_key=key if is_pol else "999",
        source_record_id=999,
        source_version=1,
        chunk_index=0,
        title=doc_key,
        section_title="",
        content="text",
        score=0.9,
        rrf_score=0.03,
        metadata={"doc_code": key} if is_pol else {"seed_key": key},
    )


class TestRagEvalBenchmark:
    def test_golden_set_and_url_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert NEGATIVE_ABSTENTION_MIN_RATE == 0.80
        assert HYBRID_HIT_AT_5_MIN_RATE == 0.80
        assert HYBRID_MRR_MIN_RATE == 0.70
        assert SEARCH_MODES == (SearchMode.VECTOR, SearchMode.LEXICAL, SearchMode.HYBRID_RERANK)

        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)
        assert len(queries) == 20
        assert all(isinstance(q, GoldenQuery) for q in queries)
        counts = Counter(q.bucket for q in queries)
        assert all(counts[b] == 4 for b in REQUIRED_BUCKETS)

        policies = json.loads((SEED_DIR / "policies.json").read_text(encoding="utf-8"))
        posts = json.loads((SEED_DIR / "posts.json").read_text(encoding="utf-8"))
        valid_keys = {f"policy:{p['doc_code']}" for p in policies} | {f"post:{p['seed_key']}" for p in posts}
        for q in queries:
            if q.bucket == "negative_unanswerable":
                assert q.expected_doc_keys == []
            else:
                assert q.expected_doc_keys and all(k in valid_keys for k in q.expected_doc_keys)

        monkeypatch.delenv("RETRIEVAL_SERVICE_URL", raising=False)
        monkeypatch.setenv("RETRIEVAL_HOST_PORT", "8012")
        s = _BenchmarkEnvSettings(_env_file=None, retrieval_service_url="http://retrieval-service:8002")
        assert resolve_retrieval_url(s) == "http://localhost:8012"
        assert (
            resolve_retrieval_url(s, retrieval_url_override="http://retrieval-service:9002") == "http://localhost:9002"
        )

    def test_doc_key_normalization_metrics_and_gates(self) -> None:
        assert normalize_doc_key(_make_item("post:seed_dec_dinner")) == "post:seed_dec_dinner"
        assert normalize_doc_key(_make_item("policy:POL-EXPENSE")) == "policy:POL-EXPENSE"
        assert (
            normalize_doc_key({"source_type": "BOARD_POST", "doc_key": "", "source_key": "42", "source_record_id": 42})
            == "post:42"
        )

        retrieved = ["post:a", "policy:POL-EXPENSE", "post:b", "post:seed_dec_dinner"]
        assert compute_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:d"], k=5) == 1.0
        assert compute_all_expected_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:seed_dec_dinner"], k=5) == 1.0
        assert compute_all_expected_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:d"], k=5) == 0.0
        assert compute_mrr(retrieved, ["policy:POL-EXPENSE"]) == pytest.approx(0.5)
        assert compute_mrr(retrieved, ["unknown"]) == 0.0

        abs_resp = SearchResponse(
            query="q",
            mode=SearchMode.HYBRID_RERANK,
            abstained=True,
            signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS,
            items=[],
        )
        hit_resp = SearchResponse(
            query="q",
            mode=SearchMode.HYBRID_RERANK,
            abstained=False,
            signal=RetrievalSignal.OK,
            items=[_make_item("policy:POL-EXPENSE")],
        )
        assert is_abstained_response(abs_resp) is True and is_abstained_response(hit_resp) is False
        assert compute_negative_abstention_rate([abs_resp, abs_resp, abs_resp, hit_resp]) == pytest.approx(0.75)

        ok_gates = evaluate_retrieval_gates(
            {
                "vector": {"hit_at_5": 0.90, "mrr": 0.85, "negative_abstention": 0.0},
                "hybrid_rerank": {"hit_at_5": 0.95, "mrr": 0.90, "negative_abstention": 0.80},
            }
        )
        assert ok_gates["pass"] is True
        fail_gates = evaluate_retrieval_gates(
            {
                "vector": {"hit_at_5": 0.90, "mrr": 0.85, "negative_abstention": 0.0},
                "hybrid_rerank": {"hit_at_5": 0.85, "mrr": 0.80, "negative_abstention": 0.50},
            }
        )
        assert fail_gates["pass"] is False

        collapse_gates = evaluate_retrieval_gates(
            {
                "vector": {"hit_at_5": 0.0, "mrr": 0.0, "negative_abstention": 1.0},
                "hybrid_rerank": {"hit_at_5": 0.0, "mrr": 0.0, "negative_abstention": 1.0},
            }
        )
        assert collapse_gates["hybrid_hit_ge_vector"] is True
        assert collapse_gates["hybrid_mrr_ge_vector"] is True
        assert collapse_gates["hybrid_hit_ge_floor"] is False
        assert collapse_gates["hybrid_mrr_ge_floor"] is False
        assert collapse_gates["pass"] is False

    async def test_run_retrieval_benchmark_and_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from scripts.eval import retrieval as retrieval_mod

        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)

        class _FakeClient:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            async def search(
                self, query: str, *, top_k: int = 5, mode: SearchMode = SearchMode.HYBRID_RERANK
            ) -> SearchResponse:
                del top_k
                q_obj = next(q for q in queries if q.query == query)
                if q_obj.bucket == "negative_unanswerable":
                    return SearchResponse(
                        query=query, mode=mode, abstained=True, signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS, items=[]
                    )
                items = [_make_item(k) for k in q_obj.expected_doc_keys]
                if mode == SearchMode.VECTOR:
                    items = [_make_item("post:seed_new_year_kickoff"), *items]
                return SearchResponse(query=query, mode=mode, abstained=False, signal=RetrievalSignal.OK, items=items)

            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(retrieval_mod, "RetrievalClient", _FakeClient)
        bench = await run_retrieval_benchmark(
            retrieval_url="http://localhost:8002", internal_api_token="tok", golden_queries=queries
        )
        assert bench["gates"]["pass"] is True
        assert bench["modes"]["hybrid_rerank"]["hit_at_5"] == pytest.approx(1.0)
        assert bench["modes"]["hybrid_rerank"]["mrr"] == pytest.approx(1.0)
        assert (
            summarize_retrieval_mode(
                SearchMode.HYBRID_RERANK,
                queries,
                {
                    q.id: SearchResponse(
                        query=q.query,
                        mode=SearchMode.HYBRID_RERANK,
                        abstained=True,
                        signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS,
                        items=[],
                    )
                    for q in queries
                },
                {},
            )["negative_abstention"]
            == 1.0
        )

        text = format_report_text({"retrieval": bench, "overall_pass": True})
        assert "OVERALL BENCHMARK GATE: PASS" in text

        code, report = await run_retrieval_benchmarks(
            argparse.Namespace(golden_set=str(DEFAULT_GOLDEN_SET_PATH), top_k=5, retrieval_url="http://localhost:8002")
        )
        assert code == 0 and report["overall_pass"] is True

    def test_cli_main_writes_output_json_and_exits_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts.eval import retrieval as retrieval_mod

        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)

        class _FakeClient:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            async def search(
                self, query: str, *, top_k: int = 5, mode: SearchMode = SearchMode.HYBRID_RERANK
            ) -> SearchResponse:
                del top_k
                q_obj = next(q for q in queries if q.query == query)
                if q_obj.bucket == "negative_unanswerable":
                    return SearchResponse(
                        query=query, mode=mode, abstained=True, signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS, items=[]
                    )
                return SearchResponse(
                    query=query,
                    mode=mode,
                    abstained=False,
                    signal=RetrievalSignal.OK,
                    items=[_make_item(k) for k in q_obj.expected_doc_keys],
                )

            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(retrieval_mod, "RetrievalClient", _FakeClient)
        out_json = tmp_path / "bench.json"
        monkeypatch.setattr(
            "sys.argv",
            ["eval_benchmark.py", "--retrieval-url", "http://localhost:8002", "--output-json", str(out_json)],
        )
        with pytest.raises(SystemExit) as exit_info:
            main()
        assert exit_info.value.code == 0
        assert out_json.is_file()
        assert "OVERALL BENCHMARK GATE: PASS" in capsys.readouterr().out
