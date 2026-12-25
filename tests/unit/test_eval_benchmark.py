from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from shared.contracts.enums import RetrievalSignal, SearchMode, SourceType
from shared.contracts.ids import new_uuidv7
from shared.contracts.retrieval import SearchItem, SearchResponse
from tools.eval.config import (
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
from tools.eval.metrics import (
    compute_all_expected_hit_at_k,
    compute_hit_at_k,
    compute_mrr,
    compute_negative_abstention_rate,
    is_abstained_response,
    normalize_doc_key,
    to_display_doc_key,
    to_scoring_doc_key,
)
from tools.eval.report import format_report_text
from tools.eval.retrieval import (
    evaluate_retrieval_gates,
    run_retrieval_benchmark,
    summarize_retrieval_mode,
)
from tools.eval.runner import main, run_retrieval_benchmarks

ROOT_DIR = Path(__file__).resolve().parents[2]
SEED_DIR = ROOT_DIR / "data" / "seed"


def _make_item(doc_key: str, *, alias_to_uuid: dict[str, str] | None = None) -> SearchItem:
    is_pol = doc_key.startswith("policy:")
    raw_key = doc_key.split(":", 1)[1]
    resolved_key = raw_key
    if not is_pol and alias_to_uuid and raw_key in alias_to_uuid:
        resolved_key = alias_to_uuid[raw_key]
    canonical_doc_key = f"policy:{resolved_key}" if is_pol else f"post:{resolved_key}"
    return SearchItem(
        chunk_id=new_uuidv7(),
        source_id=f"{canonical_doc_key}:v1#c0",
        doc_key=canonical_doc_key,
        source_type=SourceType.POLICY_DOC if is_pol else SourceType.BOARD_POST,
        source_key=resolved_key,
        source_version=1,
        chunk_index=0,
        title=f"제목:{doc_key}",
        section_title="",
        content="text",
        content_hash="a" * 64,
        score=0.9,
        rrf_score=0.03,
        metadata=(
            {"doc_code": resolved_key}
            if is_pol
            else {"dept_code": "GA", "department_name": "총무팀", "category": "NOTICE"}
        ),
    )


class TestRagEvalBenchmark:
    def test_golden_set_alias_maps_and_url_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert NEGATIVE_ABSTENTION_MIN_RATE == 0.80
        assert HYBRID_HIT_AT_5_MIN_RATE == 0.80
        assert HYBRID_MRR_MIN_RATE == 0.70
        assert SEARCH_MODES == (SearchMode.VECTOR, SearchMode.LEXICAL, SearchMode.HYBRID_RERANK)

        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)
        assert len(queries) == 20
        assert all(isinstance(q, GoldenQuery) for q in queries)
        counts = Counter(q.bucket for q in queries)
        assert all(counts[b] == 4 for b in REQUIRED_BUCKETS)

        alias_to_uuid, uuid_to_alias, uuid_to_title = load_post_alias_maps(DEFAULT_SEED_POSTS_PATH)
        assert len(alias_to_uuid) == 15
        assert len(uuid_to_alias) == 15
        assert len(uuid_to_title) == 15
        validate_golden_set_aliases(queries, alias_to_uuid)

        posts = json.loads((SEED_DIR / "posts.json").read_text(encoding="utf-8"))
        post_uuids = [UUID(p["id"]) for p in posts]
        assert post_uuids == sorted(post_uuids)
        assert all(u.version == 7 for u in post_uuids)
        assert all("eval_alias" in p for p in posts)

        bad_query = GoldenQuery(
            id="Q_BAD",
            bucket="pure_semantic",
            query="없는 별칭",
            expected_doc_keys=["post:seed_does_not_exist"],
        )
        with pytest.raises(ValueError, match="seed_does_not_exist"):
            validate_golden_set_aliases([bad_query], alias_to_uuid)

        policies = json.loads((SEED_DIR / "policies.json").read_text(encoding="utf-8"))
        valid_keys = {f"policy:{p['doc_code']}" for p in policies} | {f"post:{alias}" for alias in alias_to_uuid}
        for q in queries:
            if q.bucket == "negative_unanswerable":
                assert q.expected_doc_keys == []
            else:
                assert q.expected_doc_keys and all(k in valid_keys for k in q.expected_doc_keys)

        monkeypatch.delenv("RETRIEVAL_SERVICE_URL", raising=False)
        monkeypatch.setenv("RETRIEVAL_HOST_PORT", "8012")
        s = _BenchmarkEnvSettings(_env_file=None, retrieval_service_url="http://knowledge-api:8002")
        assert resolve_retrieval_url(s) == "http://localhost:8012"
        assert resolve_retrieval_url(s, retrieval_url_override="http://knowledge-api:9002") == "http://localhost:9002"

    def test_doc_key_normalization_bidirectional_alias_metrics_and_gates(self) -> None:
        alias_to_uuid, uuid_to_alias, _ = load_post_alias_maps(DEFAULT_SEED_POSTS_PATH)
        dinner_uuid = alias_to_uuid["seed_dec_dinner"]

        assert normalize_doc_key(_make_item("post:seed_dec_dinner", alias_to_uuid=alias_to_uuid)) == (
            f"post:{dinner_uuid}"
        )
        assert normalize_doc_key(_make_item("policy:POL-EXPENSE")) == "policy:POL-EXPENSE"
        assert (
            normalize_doc_key(
                _make_item("post:seed_dec_dinner", alias_to_uuid=alias_to_uuid).model_copy(update={"doc_key": ""})
            )
            == f"post:{dinner_uuid}"
        )

        assert to_scoring_doc_key("post:seed_dec_dinner", alias_to_uuid) == f"post:{dinner_uuid}"
        assert to_display_doc_key(f"post:{dinner_uuid}", uuid_to_alias) == "post:seed_dec_dinner"
        assert to_scoring_doc_key("policy:POL-EXPENSE", alias_to_uuid) == "policy:POL-EXPENSE"
        assert to_display_doc_key("policy:POL-EXPENSE", uuid_to_alias) == "policy:POL-EXPENSE"

        retrieved = ["post:a", "policy:POL-EXPENSE", "post:b", f"post:{dinner_uuid}"]
        assert compute_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:d"], k=5) == 1.0
        assert compute_all_expected_hit_at_k(retrieved, ["policy:POL-EXPENSE", f"post:{dinner_uuid}"], k=5) == 1.0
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

    async def test_run_retrieval_benchmark_restores_aliases_and_formats_failed_report(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tools.eval import retrieval as retrieval_mod

        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)
        alias_to_uuid, uuid_to_alias, uuid_to_title = load_post_alias_maps(DEFAULT_SEED_POSTS_PATH)
        distractor_uuid = str(new_uuidv7())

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
                items = [_make_item(k, alias_to_uuid=alias_to_uuid) for k in q_obj.expected_doc_keys]
                if mode == SearchMode.VECTOR:
                    items = [_make_item(f"post:{distractor_uuid}"), *items]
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
        # Detail records restore post:<eval_alias> even though SearchItem carried post:<uuid>
        q13 = next(r for r in bench["modes"]["hybrid_rerank"]["queries"] if r["id"] == "Q13")
        assert q13["expected_doc_keys"] == ["policy:POL-EXPENSE", "post:seed_dec_dinner"]
        assert q13["retrieved_doc_keys"] == ["policy:POL-EXPENSE", "post:seed_dec_dinner"]

        # Verify failed-query summary section prints post:<eval_alias> and post title
        failed_summary = summarize_retrieval_mode(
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
            alias_to_uuid=alias_to_uuid,
            uuid_to_alias=uuid_to_alias,
            uuid_to_title=uuid_to_title,
        )
        assert failed_summary["negative_abstention"] == 1.0
        fail_report_text = format_report_text(
            {
                "retrieval": {
                    "modes": {
                        SearchMode.VECTOR: failed_summary,
                        SearchMode.LEXICAL: failed_summary,
                        SearchMode.HYBRID_RERANK: failed_summary,
                    },
                    "gates": {
                        "hybrid_hit_ge_vector": True,
                        "hybrid_mrr_ge_vector": True,
                        "hybrid_hit_ge_floor": False,
                        "hybrid_mrr_ge_floor": False,
                        "negative_abstention_ge_80pct": True,
                        "pass": False,
                    },
                },
                "overall_pass": False,
            }
        )
        assert "post:seed_dec_dinner" in fail_report_text
        assert "12월 연말 팀 회식비 한시 상향 안내" in fail_report_text

        text = format_report_text({"retrieval": bench, "overall_pass": True})
        assert "OVERALL BENCHMARK GATE: PASS" in text
        assert "Failed Queries (hybrid_rerank): none" in text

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
        from tools.eval import retrieval as retrieval_mod

        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)
        alias_to_uuid, _, _ = load_post_alias_maps(DEFAULT_SEED_POSTS_PATH)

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
                    items=[_make_item(k, alias_to_uuid=alias_to_uuid) for k in q_obj.expected_doc_keys],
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

    def test_eval_benchmark_cli_entrypoint_help_exits_zero(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT_DIR / "tools" / "eval_benchmark.py"), "--help"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "--golden-set" in proc.stdout
