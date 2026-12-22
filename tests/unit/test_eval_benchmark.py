from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.ops.chat.sse import compute_recursion_limit
from app.shared.enums import RetrievalSignal, SearchMode, SourceType
from app.shared.retrieval_contracts import SearchItem, SearchResponse
from scripts.eval_benchmark import (
    DEFAULT_GOLDEN_SET_PATH,
    DEFAULT_MODEL_PRICING_USD,
    REQUIRED_BUCKETS,
    FaithfulnessSample,
    ModelPricing,
    SlidingWindowRpmPacer,
    TokenUsageCollectorCallback,
    _BenchmarkEnvSettings,
    compute_all_expected_hit_at_k,
    compute_hit_at_k,
    compute_mrr,
    compute_negative_abstention_rate,
    estimate_token_cost_usd,
    evaluate_citation_grounding,
    evaluate_retrieval_gates,
    evaluate_routing_gates,
    extract_citation_references,
    format_report_text,
    load_golden_set,
    load_pricing_table,
    normalize_doc_key,
    resolve_benchmark_urls,
    resolve_host_ops_dsn,
    summarize_faithfulness_smoke,
    summarize_retrieval_mode,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
SEED_DIR = ROOT_DIR / "data" / "seed"


class TestGoldenSetIntegrity:
    def test_golden_set_has_20_queries_across_5_buckets_aligned_with_seed_data(self) -> None:
        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)
        assert len(queries) == 20

        bucket_counts = Counter(q.bucket for q in queries)
        for bucket in REQUIRED_BUCKETS:
            assert bucket_counts[bucket] == 4, f"Expected 4 queries in bucket '{bucket}', got {bucket_counts[bucket]}"

        policies = json.loads((SEED_DIR / "policies.json").read_text(encoding="utf-8"))
        posts = json.loads((SEED_DIR / "posts.json").read_text(encoding="utf-8"))
        valid_doc_keys = {f"policy:{p['doc_code']}" for p in policies} | {f"post:{p['seed_key']}" for p in posts}

        for q in queries:
            if q.bucket == "negative_unanswerable":
                assert q.expected_doc_keys == [], f"{q.id} is negative and must have empty expected_doc_keys"
            else:
                assert len(q.expected_doc_keys) >= 1, f"{q.id} must have >= 1 expected_doc_keys"
                for key in q.expected_doc_keys:
                    assert key in valid_doc_keys, f"{q.id} references unknown seed doc_key: {key}"
            if q.bucket == "multi_doc_cross":
                assert len(q.expected_doc_keys) >= 2, f"multi_doc_cross {q.id} must cross >= 2 docs"
                assert any(k.startswith("policy:") for k in q.expected_doc_keys)
                assert any(k.startswith("post:") for k in q.expected_doc_keys)

        # Scenario 2 cross-doc query must be present
        assert any(
            q.bucket == "multi_doc_cross" and set(q.expected_doc_keys) == {"policy:POL-EXPENSE", "post:seed_dec_dinner"}
            for q in queries
        )


class TestDocKeyNormalizationAndMetrics:
    def test_normalize_doc_key_resolves_seed_key_from_numeric_post_doc_key(self) -> None:
        # Numeric doc_key="post:1" with metadata["seed_key"]="seed_dec_dinner" MUST normalize to "post:seed_dec_dinner"
        post_item = SearchItem(
            source_id="post:1:v1#c0",
            doc_key="post:1",
            source_type=SourceType.BOARD_POST,
            source_key="1",
            source_record_id=1,
            source_version=1,
            chunk_index=0,
            title="12월 연말 회식비 예외 안내",
            section_title="",
            content="...",
            score=0.95,
            rrf_score=0.04,
            metadata={"seed_key": "seed_dec_dinner", "department": "총무팀"},
        )
        assert normalize_doc_key(post_item) == "post:seed_dec_dinner"

        # Already seed-keyed doc_key
        assert (
            normalize_doc_key(
                {
                    "source_type": "BOARD_POST",
                    "doc_key": "post:seed_vpn_maintenance",
                    "source_key": "3",
                    "source_record_id": 3,
                    "metadata": {},
                }
            )
            == "post:seed_vpn_maintenance"
        )

        # Policy item with doc_code metadata and versioned fallback
        policy_item = SearchItem(
            source_id="policy:POL-EXPENSE:v2#c3",
            doc_key="policy:POL-EXPENSE:v2#c3",
            source_type=SourceType.POLICY_DOC,
            source_key="POL-EXPENSE",
            source_record_id=7,
            source_version=2,
            chunk_index=3,
            title="경비 규정",
            section_title="제4조",
            content="...",
            score=0.91,
            rrf_score=0.03,
            metadata={"doc_code": "POL-EXPENSE"},
        )
        assert normalize_doc_key(policy_item) == "policy:POL-EXPENSE"

        # Fallback numeric board post without seed_key
        assert (
            normalize_doc_key(
                {
                    "source_type": "BOARD_POST",
                    "doc_key": "",
                    "source_key": "42",
                    "source_record_id": 42,
                    "metadata": {},
                }
            )
            == "post:42"
        )

    def test_hit_mrr_all_expected_and_negative_abstention_edge_cases(self) -> None:
        retrieved = ["post:a", "policy:POL-EXPENSE", "post:b", "post:seed_dec_dinner", "post:c", "post:d"]
        assert compute_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:seed_dec_dinner"], k=5) == 1.0
        assert compute_all_expected_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:seed_dec_dinner"], k=5) == 1.0
        assert compute_all_expected_hit_at_k(retrieved, ["policy:POL-EXPENSE", "post:d"], k=5) == 0.0
        assert compute_hit_at_k(retrieved, ["post:d"], k=5) == 0.0
        assert compute_hit_at_k([], ["policy:POL-EXPENSE"], k=5) == 0.0
        assert compute_hit_at_k(retrieved, [], k=5) == 0.0

        assert compute_mrr(retrieved, ["post:a"]) == pytest.approx(1.0)
        assert compute_mrr(retrieved, ["policy:POL-EXPENSE"]) == pytest.approx(0.5)
        assert compute_mrr(retrieved, ["post:seed_dec_dinner", "policy:POL-EXPENSE"]) == pytest.approx(0.5)
        assert compute_mrr(retrieved, ["post:seed_dec_dinner"]) == pytest.approx(0.25)
        assert compute_mrr(retrieved, ["policy:UNKNOWN"]) == 0.0
        assert compute_mrr(retrieved, []) == 0.0

        abstained_resp = SearchResponse(
            query="구내식당 메뉴",
            mode=SearchMode.HYBRID_RERANK,
            abstained=True,
            signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS,
            items=[],
        )
        fp_resp = SearchResponse(
            query="주차장 요금",
            mode=SearchMode.HYBRID_RERANK,
            abstained=False,
            signal=RetrievalSignal.OK,
            items=[
                SearchItem(
                    source_id="post:1:v1#c0",
                    doc_key="post:1",
                    source_type=SourceType.BOARD_POST,
                    source_key="1",
                    source_record_id=1,
                    source_version=1,
                    chunk_index=0,
                    title="t",
                    section_title="",
                    content="c",
                    score=0.4,
                    rrf_score=0.01,
                )
            ],
        )
        assert compute_negative_abstention_rate(
            [abstained_resp, abstained_resp, abstained_resp, fp_resp]
        ) == pytest.approx(0.75)
        assert compute_negative_abstention_rate([abstained_resp] * 4) == pytest.approx(1.0)
        assert compute_negative_abstention_rate([]) == 0.0

    def test_summarize_retrieval_mode_and_gates_and_report_formatting(self) -> None:
        queries = load_golden_set(DEFAULT_GOLDEN_SET_PATH)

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

        hybrid_resps: dict[str, SearchResponse] = {}
        vector_resps: dict[str, SearchResponse] = {}
        lexical_resps: dict[str, SearchResponse] = {}
        latencies = {q.id: 120.0 for q in queries}

        for q in queries:
            if q.bucket == "negative_unanswerable":
                hybrid_resps[q.id] = SearchResponse(
                    query=q.query,
                    mode=SearchMode.HYBRID_RERANK,
                    abstained=True,
                    signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS,
                    items=[],
                )
                vector_resps[q.id] = SearchResponse(
                    query=q.query,
                    mode=SearchMode.VECTOR,
                    abstained=False,
                    signal=RetrievalSignal.OK,
                    items=[_make_item("policy:POL-EXPENSE")],
                )
                lexical_resps[q.id] = SearchResponse(
                    query=q.query,
                    mode=SearchMode.LEXICAL,
                    abstained=True,
                    signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS,
                    items=[],
                )
            else:
                hybrid_resps[q.id] = SearchResponse(
                    query=q.query,
                    mode=SearchMode.HYBRID_RERANK,
                    abstained=False,
                    signal=RetrievalSignal.OK,
                    items=[_make_item(k) for k in q.expected_doc_keys],
                )
                # Put a distractor at rank 1 for vector so MRR is strictly lower than hybrid
                vector_resps[q.id] = SearchResponse(
                    query=q.query,
                    mode=SearchMode.VECTOR,
                    abstained=False,
                    signal=RetrievalSignal.OK,
                    items=[_make_item("post:seed_new_year_kickoff"), _make_item(q.expected_doc_keys[0])],
                )
                lexical_resps[q.id] = SearchResponse(
                    query=q.query,
                    mode=SearchMode.LEXICAL,
                    abstained=False,
                    signal=RetrievalSignal.OK,
                    items=[_make_item(q.expected_doc_keys[0])],
                )

        summaries = {
            "vector": summarize_retrieval_mode(SearchMode.VECTOR, queries, vector_resps, latencies),
            "lexical": summarize_retrieval_mode(SearchMode.LEXICAL, queries, lexical_resps, latencies),
            "hybrid_rerank": summarize_retrieval_mode(SearchMode.HYBRID_RERANK, queries, hybrid_resps, latencies),
        }
        assert summaries["hybrid_rerank"]["hit_at_5"] == pytest.approx(1.0)
        assert summaries["hybrid_rerank"]["mrr"] == pytest.approx(1.0)
        assert summaries["hybrid_rerank"]["negative_abstention"] == pytest.approx(1.0)
        assert summaries["hybrid_rerank"]["multi_doc_all_hit_at_5"] == pytest.approx(1.0)
        assert summaries["vector"]["mrr"] == pytest.approx(0.5)

        gates = evaluate_retrieval_gates(summaries)
        assert gates["pass"] is True

        text = format_report_text(
            {
                "retrieval": {"modes": summaries, "gates": gates},
                "overall_pass": True,
            }
        )
        assert "hybrid_rerank" in text
        assert "OVERALL BENCHMARK GATE: PASS" in text


class TestPricingAndTokenCollector:
    def test_estimate_token_cost_usd_and_custom_pricing_override(self) -> None:
        # 1,000 input ($0.10/1M = $0.0001) + 500 output ($0.40/1M = $0.0002) = $0.0003
        cost = estimate_token_cost_usd(
            model_name="gemini/gemini-3.5-flash-lite",
            input_tokens=1_000,
            output_tokens=500,
        )
        assert cost == pytest.approx(0.0003)

        # Negative tokens clamp safely to 0
        assert estimate_token_cost_usd(model_name="gemini-3.5-flash-lite", input_tokens=-5, output_tokens=0) == 0.0

        # Custom JSON override via load_pricing_table
        custom = load_pricing_table(json.dumps({"gemini/gemini-3.5-flash-lite": {"input": 1.0, "output": 2.0}}))
        assert custom["gemini-3.5-flash-lite"] == ModelPricing(input_per_1m_usd=1.0, output_per_1m_usd=2.0)
        assert estimate_token_cost_usd(
            model_name="gemini-3.5-flash-lite",
            input_tokens=1_000,
            output_tokens=1_000,
            pricing_table=custom,
        ) == pytest.approx(0.003)

    async def test_token_usage_collector_reads_usage_metadata_and_llm_output_fallback(self) -> None:
        collector = TokenUsageCollectorCallback()
        # LangChain CallbackManager.merge() places handlers into a set(), so handler MUST be hashable
        assert hash(collector) is not None
        assert collector in {collector}

        # 1. Primary path: AIMessage.usage_metadata + litellm_model_name header metadata
        await collector.on_llm_end(
            LLMResult(
                generations=[
                    [
                        ChatGeneration(
                            message=AIMessage(
                                content="hi",
                                response_metadata={"litellm_model_name": "gemini/gemini-3.5-flash-lite"},
                                usage_metadata={"input_tokens": 200, "output_tokens": 50, "total_tokens": 250},
                            )
                        )
                    ]
                ],
                llm_output=None,
            )
        )
        # 2. Fallback path: llm_output token_usage
        await collector.on_llm_end(
            LLMResult(
                generations=[[ChatGeneration(message=AIMessage(content="ok"))]],
                llm_output={
                    "model_name": "gemini/gemini-3.1-flash-lite",
                    "token_usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
                },
            )
        )

        assert len(collector.calls) == 2
        assert collector.calls[0].model_name == "gemini-3.5-flash-lite"
        assert collector.calls[1].model_name == "gemini-3.1-flash-lite"
        assert collector.total_input_tokens == 300
        assert collector.total_output_tokens == 75
        assert collector.total_tokens == 375
        assert collector.total_cost_usd == pytest.approx(0.00006)

    def test_sliding_window_rpm_pacer_enforces_budget_and_disables_at_zero(self) -> None:
        disabled = SlidingWindowRpmPacer(rpm_limit=0)
        disabled.record_calls(50, now=100.0)
        assert disabled.compute_wait_sec(needed_calls=4, now=100.0) == 0.0

        pacer = SlidingWindowRpmPacer(rpm_limit=10, window_sec=60.0)
        pacer.record_calls(4, now=10.0)
        pacer.record_calls(4, now=20.0)
        # 8 recorded; needing 2 fits within 10 -> 0s wait
        assert pacer.compute_wait_sec(needed_calls=2, now=25.0) == 0.0
        # 8 recorded; needing 4 exceeds 10 by 2 -> must wait until 2nd oldest (ts=10.0) expires at 70.0 -> 45s
        assert pacer.compute_wait_sec(needed_calls=4, now=25.0) == pytest.approx(45.0)
        # After window passes, old entries prune -> 0s wait
        assert pacer.compute_wait_sec(needed_calls=4, now=85.0) == 0.0

    def test_evaluate_retrieval_gates_rejects_regression_or_low_abstention(self) -> None:
        base = {
            "vector": {"hit_at_5": 0.90, "mrr": 0.85, "negative_abstention": 0.0},
            "hybrid_rerank": {"hit_at_5": 0.95, "mrr": 0.90, "negative_abstention": 0.80},
        }
        assert evaluate_retrieval_gates(base)["pass"] is True

        # Lower Hit@5 fails
        low_hit = {
            "vector": base["vector"],
            "hybrid_rerank": {"hit_at_5": 0.85, "mrr": 0.90, "negative_abstention": 1.0},
        }
        res_hit = evaluate_retrieval_gates(low_hit)
        assert res_hit["hybrid_hit_ge_vector"] is False
        assert res_hit["pass"] is False

        # Lower MRR fails
        low_mrr = {
            "vector": base["vector"],
            "hybrid_rerank": {"hit_at_5": 0.95, "mrr": 0.80, "negative_abstention": 1.0},
        }
        res_mrr = evaluate_retrieval_gates(low_mrr)
        assert res_mrr["hybrid_mrr_ge_vector"] is False
        assert res_mrr["pass"] is False

        # Negative abstention < 80% (e.g., 2/4 = 0.50 or 3/4 = 0.75) fails
        low_neg = {
            "vector": base["vector"],
            "hybrid_rerank": {"hit_at_5": 1.0, "mrr": 1.0, "negative_abstention": 0.75},
        }
        res_neg = evaluate_retrieval_gates(low_neg)
        assert res_neg["negative_abstention_ge_80pct"] is False
        assert res_neg["pass"] is False

    def test_host_dsn_and_url_resolution_honors_local_port_overrides_and_flash_pricing(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("OPS_DB_DSN", raising=False)
        monkeypatch.delenv("LITELLM_LLM_BASE_URL", raising=False)
        monkeypatch.delenv("RETRIEVAL_SERVICE_URL", raising=False)
        monkeypatch.delenv("MCP_SERVER_URL", raising=False)
        monkeypatch.setenv("POSTGRES_HOST_PORT", "5433")
        monkeypatch.setenv("LITELLM_HOST_PORT", "4001")

        # Even when .env has localhost:5432, explicit POSTGRES_HOST_PORT=5433 MUST be applied
        s_local = _BenchmarkEnvSettings(ops_db_dsn="postgresql://ops_api_rw:ops_rw_pass@localhost:5432/ops_flow")
        assert resolve_host_ops_dsn(s_local) == "postgresql://ops_api_rw:ops_rw_pass@localhost:5433/ops_flow"

        # Docker service hostname rewrites to localhost with overridden port
        s_docker = _BenchmarkEnvSettings(ops_db_dsn="postgresql://ops_api_rw:ops_rw_pass@postgres:5432/ops_flow")
        assert resolve_host_ops_dsn(s_docker) == "postgresql://ops_api_rw:ops_rw_pass@localhost:5433/ops_flow"

        # CLI override always wins
        assert (
            resolve_host_ops_dsn(s_docker, "postgresql://custom@127.0.0.1:5999/db")
            == "postgresql://custom@127.0.0.1:5999/db"
        )

        ret_url, llm_url, mcp_url = resolve_benchmark_urls(s_docker)
        assert ret_url == "http://localhost:8002"
        assert llm_url == "http://localhost:4001/v1"
        assert mcp_url == "http://localhost:8001/mcp"

        # Non-lite Flash / Pro models exist in pricing table (not silently priced as flash-lite)
        assert (
            DEFAULT_MODEL_PRICING_USD["gemini-3.5-flash"].input_per_1m_usd
            > DEFAULT_MODEL_PRICING_USD["gemini-3.5-flash-lite"].input_per_1m_usd
        )
        assert (
            DEFAULT_MODEL_PRICING_USD["gemini-3-flash-preview"].output_per_1m_usd
            > DEFAULT_MODEL_PRICING_USD["gemini-3.5-flash-lite"].output_per_1m_usd
        )

    def test_evaluate_routing_gates_conditional_latency_and_accuracy_guards(self) -> None:
        base_on = {
            "queries_count": 4,
            "simple_routed_count": 4,
            "avg_latency_ms": 5000.0,
            "total_input_tokens": 650,
            "total_output_tokens": 190,
            "total_tokens": 840,
            "estimated_cost_usd": 0.00014,
            "models_used": ["gemini-3.5-flash-lite"],
            "runs": [{"models_used": ["gemini-3.5-flash-lite"]}] * 4,
        }
        base_off = {
            "queries_count": 4,
            "simple_routed_count": 0,
            "avg_latency_ms": 3000.0,
            "total_input_tokens": 5600,
            "total_output_tokens": 190,
            "total_tokens": 5790,
            "estimated_cost_usd": 0.00064,
            "models_used": ["gemini-3.5-flash-lite"],
            "runs": [{"models_used": ["gemini-3.5-flash-lite"]}] * 4,
        }

        # 1. Homogeneous model chain: latency is reported honestly (False) as informational_same_model,
        #    while all_simple_routed + tokens + cost pass the gate.
        same = evaluate_routing_gates(base_on, base_off)
        assert same["same_underlying_model"] is True
        assert same["latency_gate_mode"] == "informational_same_model"
        assert same["avg_latency_on_lt_off"] is False
        assert same["all_simple_routed"] is True
        assert same["total_tokens_on_lt_off"] is True
        assert same["token_cost_on_lt_off"] is True
        assert same["pass"] is True

        # 2. Transient 1-call fallback on ON side still recognizes same primary model via dominant frequency
        transient_fb_on = {
            **base_on,
            "models_used": ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"],
            "runs": [
                {"models_used": ["gemini-3.5-flash-lite"]},
                {"models_used": ["gemini-3.5-flash-lite"]},
                {"models_used": ["gemini-3.5-flash-lite"]},
                {"models_used": ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]},
            ],
        }
        assert evaluate_routing_gates(transient_fb_on, base_off)["same_underlying_model"] is True

        # 3. --strict-latency-gate overrides informational mode and fails when ON >= OFF latency
        strict = evaluate_routing_gates(base_on, base_off, strict_latency_gate=True)
        assert strict["latency_gate_mode"] == "required"
        assert strict["pass"] is False

        # 4. Heterogeneous model chain (distinct main model) strictly enforces latency ON < OFF
        hetero_off = {
            **base_off,
            "models_used": ["gemini-3.5-flash"],
            "runs": [{"models_used": ["gemini-3.5-flash"]}] * 4,
        }
        hetero_fail = evaluate_routing_gates(base_on, hetero_off)
        assert hetero_fail["same_underlying_model"] is False
        assert hetero_fail["latency_gate_mode"] == "required"
        assert hetero_fail["pass"] is False

        hetero_pass = evaluate_routing_gates({**base_on, "avg_latency_ms": 2000.0}, hetero_off)
        assert hetero_pass["pass"] is True

        # 5. Missing/"unknown" model attribution fails closed (cannot bypass latency gate)
        unknown_on = {**base_on, "models_used": ["unknown"], "runs": [{"models_used": ["unknown"]}] * 4}
        unknown_res = evaluate_routing_gates(unknown_on, base_off)
        assert unknown_res["same_underlying_model"] is False
        assert unknown_res["latency_gate_mode"] == "required"
        assert unknown_res["pass"] is False

        # 6. Misrouted simple query fails all_simple_routed even when tokens/cost are lower
        misrouted = evaluate_routing_gates({**base_on, "simple_routed_count": 3}, base_off)
        assert misrouted["all_simple_routed"] is False
        assert misrouted["pass"] is False

        # 7. Report text explicitly marks INFO/SKIP rather than disguising latency as PASS
        txt = format_report_text(
            {
                "routing": {
                    "routing_on": base_on,
                    "routing_off": base_off,
                    "same_underlying_model": True,
                    "latency_gate_mode": "informational_same_model",
                    "latency_reduction_pct": -66.67,
                    "cost_reduction_pct": 78.12,
                    "gates": same,
                },
                "overall_pass": True,
            }
        )
        assert "INFO/SKIP:same_model" in txt
        assert "SimpleRouted:True" in txt


class TestFaithfulnessAndRecursionLimit:
    def test_citation_grounding_and_faithfulness_smoke(self) -> None:
        sources = [
            {
                "source_id": "policy:POL-EXPENSE:v1#c3",
                "title": "사내 경비 규정",
                "content": "팀 회식비는 1인당 월 50,000원 한도 내에서 지원합니다.",
            }
        ]
        assert extract_citation_references("POL-EXPENSE (policy:POL-EXPENSE:v1#c3) 기준") == [
            "policy:POL-EXPENSE:v1#c3",
            "POL-EXPENSE",
        ]

        grounded = evaluate_citation_grounding(
            "POL-EXPENSE (policy:POL-EXPENSE:v1#c3) 기준 팀 회식비는 1인당 월 50,000원 한도입니다.",
            sources,
            query_id="q-grounded",
        )
        assert grounded.passed is True
        assert grounded.unknown_refs == []

        hallucinated_ref = evaluate_citation_grounding(
            "POL-FAKE 규정 기준 월 50,000원입니다.",
            sources,
            query_id="q-unknown-ref",
        )
        assert hallucinated_ref.passed is False
        assert hallucinated_ref.unknown_refs == ["POL-FAKE"]

        hallucinated_num = evaluate_citation_grounding(
            "POL-EXPENSE 기준 월 999,000원입니다.",
            sources,
            query_id="q-unknown-num",
        )
        assert hallucinated_num.passed is False
        assert hallucinated_num.numeric_facts_grounded is False

        abstained = evaluate_citation_grounding(
            "관련 문서를 찾지 못했습니다.",
            [],
            query_id="q-abstain",
            expected_abstention=True,
        )
        assert abstained.passed is True

        smoke = summarize_faithfulness_smoke(
            [
                FaithfulnessSample(
                    query_id="q1",
                    answer="POL-EXPENSE 기준 50,000원입니다.",
                    sources=sources,
                ),
                FaithfulnessSample(
                    query_id="q2",
                    answer="관련 문서를 찾지 못했습니다.",
                    sources=[],
                    expected_abstention=True,
                ),
            ]
        )
        assert smoke["samples_count"] == 2
        assert smoke["passed_count"] == 2
        assert smoke["pass_rate"] == 1.0
        assert compute_recursion_limit(3) == 25
        assert compute_recursion_limit(5) == 30
