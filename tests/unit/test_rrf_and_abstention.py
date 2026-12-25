from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy.dialects.postgresql import psycopg as pg_psycopg

from app.knowledge.api.main import create_retrieval_app
from app.knowledge.api.search.repository import (
    build_chunks_by_ids_stmt,
    build_dense_candidates_stmt,
    build_fts_candidates_stmt,
)
from app.knowledge.api.search.service import (
    HybridRetriever,
    RetrievalResult,
    RetrievedChunk,
    apply_rerank_cutoff,
    filter_vector_candidates,
    fuse_rrf_candidates,
    row_to_retrieved_chunk,
)
from app.knowledge.api.sync.service import build_sync_status_response, sanitize_sync_error_code
from app.knowledge.common.config import RetrievalSettings
from app.knowledge.common.ml_client import (
    EMBEDDING_DIMENSION,
    LiteLLMEmbeddings,
    LiteLLMReranker,
    MLServiceUnavailableError,
    RerankerProtocol,
    _extract_indexed_items,
)
from app.shared.contracts.enums import SearchMode, ServingStatus, SyncErrorCode, SyncStatus
from app.shared.runtime.logging import trace_id_var


def _chunk_uuid(seq: int) -> UUID:
    return UUID(f"019b76da-a800-7000-8000-{seq:012d}")


def _make_chunk(seq: int, doc_key: str, *, rrf_score: float = 0.01) -> RetrievedChunk:
    is_pol = doc_key.startswith("policy:")
    source_key = doc_key.split(":", 1)[1] if ":" in doc_key else doc_key
    return RetrievedChunk(
        chunk_id=_chunk_uuid(seq),
        source_id=f"{doc_key}:v1#c0",
        doc_key=doc_key,
        source_type="POLICY_DOC" if is_pol else "BOARD_POST",
        source_key=source_key,
        source_version=1,
        chunk_index=0,
        title=f"Title {seq}",
        section_title=f"Section {seq}",
        content=f"Content {seq}",
        content_hash=f"{seq:064x}",
        score=0.0,
        rrf_score=rrf_score,
    )


def _unit_vector(seed: float, dim: int = EMBEDDING_DIMENSION) -> list[float]:
    val = seed / math.sqrt(dim)
    return [val] * dim


class TestHybridRrfSqlAndProtocolDI:
    def test_separated_channel_and_hydration_statements_compile_expected_pg_sql(self) -> None:
        dialect = pg_psycopg.dialect()

        dense_sql = str(build_dense_candidates_stmt().compile(dialect=dialect))
        assert "knowledge.rag_chunks" in dense_sql
        assert "HALFVEC(1024)" in dense_sql
        assert "<=>" in dense_sql
        assert "LIMIT %(limit)s" in dense_sql
        assert "is_active" not in dense_sql
        assert "source_documents" not in dense_sql

        fts_sql = str(build_fts_candidates_stmt().compile(dialect=dialect))
        assert "knowledge.rag_chunks" in fts_sql
        assert "to_tsquery(" in fts_sql
        assert "ts_rank_cd(" in fts_sql
        assert "@@" in fts_sql
        assert "LIMIT %(limit)s" in fts_sql
        assert "bigm" not in fts_sql.lower()

        hydrate_sql = str(build_chunks_by_ids_stmt().compile(dialect=dialect))
        assert "JOIN knowledge.source_documents" in hydrate_sql
        assert "= ANY (%(chunk_ids)s::UUID[])" in hydrate_sql
        assert "raw_body" not in hydrate_sql
        assert "is_active" not in hydrate_sql

    def test_fuse_rrf_candidates_combines_channels_breaks_ties_deduplicates_and_caps_limit(self) -> None:
        c1, c2, c3, c4 = _chunk_uuid(1), _chunk_uuid(2), _chunk_uuid(3), _chunk_uuid(4)

        fused = fuse_rrf_candidates(
            {
                "dense": [c1, c2, c1, c3],
                "fts": [c2, c4, c2],
            },
            rrf_k=60,
            candidate_limit=3,
        )
        # c2: 1/62 + 1/61 (both channels -> #1)
        # c1: 1/61 (dense rank 1, duplicate ignored)
        # c4: 1/62 (fts rank 2), c3: 1/63 (dense rank 3 -> cut by candidate_limit=3)
        assert [item.chunk_id for item in fused] == [c2, c1, c4]
        assert fused[0].rrf_score == pytest.approx((1.0 / 62) + (1.0 / 61))
        assert fused[0].channel_ranks == {"dense": 2, "fts": 1}
        assert fused[1].channel_ranks == {"dense": 1}
        assert fused[2].channel_ranks == {"fts": 2}

        # Exact score tie breaks deterministically by chunk_id ASC
        tied = fuse_rrf_candidates({"dense": [c4], "fts": [c1]}, rrf_k=60, candidate_limit=5)
        assert [item.chunk_id for item in tied] == [c1, c4]

        # Empty channel and invalid bounds guards
        dense_only = fuse_rrf_candidates({"dense": [c3, c1], "fts": []}, rrf_k=60, candidate_limit=5)
        assert [item.chunk_id for item in dense_only] == [c3, c1]
        assert fuse_rrf_candidates({"dense": [c1]}, rrf_k=60, candidate_limit=0) == []
        assert fuse_rrf_candidates({"dense": [c1]}, rrf_k=0, candidate_limit=5) == []

    async def test_create_retrieval_app_accepts_hybrid_retriever_protocol_di(self) -> None:
        class StubHybridRetriever:
            def __init__(self) -> None:
                self.calls: list[tuple[str, int, SearchMode]] = []

            async def search(
                self,
                query: str,
                *,
                top_k: int = 5,
                mode: SearchMode = "hybrid_rerank",
            ) -> RetrievalResult:
                self.calls.append((query, top_k, mode))
                chunk = _make_chunk(1, "policy:POL-EXPENSE", rrf_score=0.049)
                return RetrievalResult(
                    query=query,
                    mode=mode,
                    items=[chunk],
                    abstained=False,
                    signal="OK",
                )

        stub = StubHybridRetriever()
        assert isinstance(stub, HybridRetriever)

        settings = RetrievalSettings(
            app_env="local",
            internal_api_token="dev-internal-token",
            allow_eval_search_mode=False,
        )
        app = create_retrieval_app(settings=settings, retriever=stub, open_db_pool=False)

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/v1/search",
                    headers={"Authorization": "Bearer dev-internal-token"},
                    json={"query": "경비 한도", "top_k": 3, "mode": "hybrid_rerank"},
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["signal"] == "OK"
        assert body["abstained"] is False
        assert len(body["items"]) == 1
        assert body["items"][0]["doc_key"] == "policy:POL-EXPENSE"
        assert stub.calls == [("경비 한도", 3, "hybrid_rerank")]


class TestRerankCutoffAndAbstention:
    def test_cutoff_filters_below_threshold_and_preserves_0_to_5_dynamic_count(self) -> None:
        candidates = [_make_chunk(i, f"policy:POL-{i}", rrf_score=0.05 - i * 0.001) for i in range(1, 8)]
        scores = [0.20, 0.92, 0.35, 0.3499, 0.81, 0.12, 0.64]

        kept, abstained = apply_rerank_cutoff(candidates, scores, threshold=0.35, top_k=5)
        assert abstained is False
        # Scores >= 0.35 are: 0.92 (id=2), 0.81 (id=5), 0.64 (id=7), 0.35 (id=3) -> 4 items
        assert [c.chunk_id for c in kept] == [_chunk_uuid(2), _chunk_uuid(5), _chunk_uuid(7), _chunk_uuid(3)]
        assert [c.score for c in kept] == [0.92, 0.81, 0.64, 0.35]

    def test_cutoff_caps_at_top_k_when_more_than_5_pass(self) -> None:
        candidates = [_make_chunk(i, f"post:p{i}") for i in range(1, 9)]
        scores = [0.40, 0.95, 0.88, 0.77, 0.66, 0.55, 0.91, 0.45]

        kept, abstained = apply_rerank_cutoff(candidates, scores, threshold=0.35, top_k=5)
        assert abstained is False
        assert len(kept) == 5
        assert [c.chunk_id for c in kept] == [
            _chunk_uuid(2),
            _chunk_uuid(7),
            _chunk_uuid(3),
            _chunk_uuid(4),
            _chunk_uuid(5),
        ]

    def test_all_below_threshold_abstains_with_empty_list(self) -> None:
        candidates = [_make_chunk(i, f"post:p{i}") for i in range(1, 5)]
        scores = [0.34, 0.12, 0.01, 0.29]

        kept, abstained = apply_rerank_cutoff(candidates, scores, threshold=0.35, top_k=5)
        assert kept == []
        assert abstained is True

    def test_empty_candidates_and_length_mismatch(self) -> None:
        kept, abstained = apply_rerank_cutoff([], [], threshold=0.35, top_k=5)
        assert kept == []
        assert abstained is True

        with pytest.raises(ValueError, match="mismatch"):
            apply_rerank_cutoff([_make_chunk(1, "policy:POL-1")], [0.5, 0.6])

    def test_non_finite_scores_are_discarded_without_corrupting_sort_order(self) -> None:
        candidates = [_make_chunk(i, f"post:p{i}") for i in range(1, 7)]
        scores = [0.60, float("nan"), 0.40, 0.95, float("inf"), float("-inf")]

        kept, abstained = apply_rerank_cutoff(candidates, scores, threshold=0.35, top_k=5)
        assert abstained is False
        assert [(c.chunk_id, c.score) for c in kept] == [
            (_chunk_uuid(4), 0.95),
            (_chunk_uuid(1), 0.60),
            (_chunk_uuid(3), 0.40),
        ]

        all_nan_kept, all_nan_abstained = apply_rerank_cutoff(
            candidates[:2], [float("nan"), float("inf")], threshold=0.35, top_k=5
        )
        assert all_nan_kept == []
        assert all_nan_abstained is True


class TestVectorCutoffRowConversionAndSyncStatusAggregation:
    def test_row_to_retrieved_chunk_handles_policy_post_fallbacks_and_non_dict_metadata(self) -> None:
        policy_chunk = row_to_retrieved_chunk(
            {
                "id": str(_chunk_uuid(10)),
                "source_type": "POLICY_DOC",
                "source_key": "POL-EXPENSE",
                "source_version": 2,
                "chunk_index": 1,
                "doc_title": None,
                "section_title": "제2조 한도",
                "content": "월 5만원",
                "content_hash": "a" * 64,
                "metadata": {"doc_code": "POL-EXPENSE-ALT"},
                "dense_rank": 1,
                "fts_rank": 3,
            },
            score=0.88,
            rrf_score=0.042,
        )
        assert policy_chunk.chunk_id == _chunk_uuid(10)
        assert policy_chunk.source_id == "policy:POL-EXPENSE-ALT:v2#c1"
        assert policy_chunk.doc_key == "policy:POL-EXPENSE-ALT"
        assert policy_chunk.title == "제2조 한도"
        assert policy_chunk.channel_ranks == {"dense": 1, "fts": 3}

        # Non-dict metadata safely collapses to {} and post title falls back to post:<source_key>
        post_chunk = row_to_retrieved_chunk(
            {
                "id": _chunk_uuid(11),
                "source_type": "BOARD_POST",
                "source_key": "post-key-1",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": None,
                "section_title": "",
                "content": "공지 내용",
                "content_hash": "b" * 64,
                "metadata": ["unexpected-list"],
            },
            score=0.5,
        )
        assert post_chunk.source_id == "post:post-key-1:v1#c0"
        assert post_chunk.doc_key == "post:post-key-1"
        assert post_chunk.title == "post:post-key-1"
        assert post_chunk.metadata == {}
        assert post_chunk.channel_ranks == {}

    def test_filter_vector_candidates_applies_threshold_skips_non_finite_preserves_dense_rank_and_guards_top_k(
        self,
    ) -> None:
        raw_rows = [
            {
                "id": _chunk_uuid(1),
                "source_type": "POLICY_DOC",
                "source_key": "POL-1",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": "규정 1",
                "section_title": "",
                "content": "내용 1",
                "content_hash": "1" * 64,
                "metadata": {},
                "cosine_sim": float("nan"),
            },
            {
                "id": _chunk_uuid(2),
                "source_type": "POLICY_DOC",
                "source_key": "POL-2",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": "규정 2",
                "section_title": "",
                "content": "내용 2",
                "content_hash": "2" * 64,
                "metadata": {},
                "cosine_sim": 0.3499,
            },
            {
                "id": _chunk_uuid(3),
                "source_type": "POLICY_DOC",
                "source_key": "POL-3",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": "규정 3",
                "section_title": "",
                "content": "내용 3",
                "content_hash": "3" * 64,
                "metadata": {},
                "cosine_sim": 0.35,
            },
            {
                "id": _chunk_uuid(4),
                "source_type": "POLICY_DOC",
                "source_key": "POL-4",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": "규정 4",
                "section_title": "",
                "content": "내용 4",
                "content_hash": "4" * 64,
                "metadata": {},
                "cosine_sim": float("inf"),
            },
            {
                "id": _chunk_uuid(5),
                "source_type": "POLICY_DOC",
                "source_key": "POL-5",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": "규정 5",
                "section_title": "",
                "content": "내용 5",
                "content_hash": "5" * 64,
                "metadata": {},
                "cosine_sim": 0.72,
            },
            {
                "id": _chunk_uuid(6),
                "source_type": "POLICY_DOC",
                "source_key": "POL-6",
                "source_version": 1,
                "chunk_index": 0,
                "doc_title": "규정 6",
                "section_title": "",
                "content": "내용 6",
                "content_hash": "6" * 64,
                "metadata": {},
                "cosine_sim": 0.65,
            },
        ]

        assert filter_vector_candidates(raw_rows, threshold=0.35, top_k=0) == []
        assert filter_vector_candidates(raw_rows, threshold=0.35, top_k=-2) == []
        assert filter_vector_candidates([], threshold=0.35, top_k=5) == []

        kept = filter_vector_candidates(raw_rows, threshold=0.35, top_k=2)
        assert [item.chunk_id for item in kept] == [_chunk_uuid(3), _chunk_uuid(5)]
        assert [item.channel_ranks for item in kept] == [{"dense": 3}, {"dense": 5}]
        assert [item.score for item in kept] == [0.35, 0.72]
        assert all("dense_rank" not in row for row in raw_rows)

    def test_sanitize_sync_error_code_and_build_sync_status_response(self) -> None:
        assert sanitize_sync_error_code(None) is None
        assert sanitize_sync_error_code("   ") is None
        assert sanitize_sync_error_code("  db_error ") == SyncErrorCode.DB_ERROR
        assert sanitize_sync_error_code("DB_ERROR") == SyncErrorCode.WORKER_ERROR
        assert sanitize_sync_error_code("UNEXPECTED_INTERNAL_CODE") == SyncErrorCode.WORKER_ERROR

        updated_at = datetime(2026, 2, 1, 12, 0, 0, tzinfo=UTC)
        resp = build_sync_status_response(
            worker_count_rows=[
                {"last_attempt_status": SyncStatus.SYNCED, "cnt": 10},
                {"last_attempt_status": SyncStatus.DEAD_LETTER, "cnt": 2},
            ],
            serving_count_rows=[
                {"serving_status": ServingStatus.ACTIVE, "cnt": 9},
                {"serving_status": ServingStatus.DELETED, "cnt": 1},
            ],
            recent_rows=[
                {
                    "source_type": "POLICY_DOC",
                    "source_key": "POL-EXPENSE",
                    "title": "경비 규정",
                    "serving_status": ServingStatus.ACTIVE,
                    "serving_version": 2,
                    "serving_op_rank": 0,
                    "last_attempt_version": 3,
                    "last_attempt_op_rank": 0,
                    "last_attempt_status": SyncStatus.FAILED,
                    "last_error_code": "UNKNOWN_RAW_ERR",
                    "retry_count": 2,
                    "updated_at": updated_at,
                }
            ],
        )
        assert resp.worker_counts.synced == 10
        assert resp.worker_counts.failed == 0
        assert resp.worker_counts.dead_letter == 2
        assert resp.serving_counts.active == 9
        assert resp.serving_counts.deleted == 1
        assert resp.serving_counts.none == 0
        assert len(resp.recent_states) == 1
        assert resp.recent_states[0].last_error_code == SyncErrorCode.WORKER_ERROR


class TestLiteLLMReranker:
    async def test_reranker_empty_input_async_makes_zero_http_calls(self) -> None:
        def forbid_handler(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP request must not be issued for empty documents")

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(forbid_handler))
        try:
            reranker = LiteLLMReranker(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=async_client,
            )
            assert isinstance(reranker, RerankerProtocol)
            assert await reranker.ascore("경비 규정", []) == []
        finally:
            await async_client.aclose()

    def test_reranker_empty_input_and_order_restoration_sync(self) -> None:
        captured: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(
                {
                    "url": str(request.url),
                    "auth": request.headers.get("authorization"),
                    "trace_id": request.headers.get("x-trace-id"),
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 1, "relevance_score": 0.95},
                        {"index": 0, "relevance_score": 0.10},
                    ]
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
            token = trace_id_var.set("trace-rerank-sync")
            try:
                reranker = LiteLLMReranker(
                    base_url="http://mock-litellm:4000/v1",
                    api_key="sk-rerank",
                    model="ops-rerank",
                    http_client=sync_client,
                )
                assert reranker.score("경비 규정", []) == []
                assert captured == []

                scores = reranker.score("회식비 한도", ["doc-0", "doc-1"])
                assert scores == pytest.approx([0.10, 0.95])
                assert len(captured) == 1
                assert captured[0]["url"] == "http://mock-litellm:4000/v1/rerank"
                assert captured[0]["auth"] == "Bearer sk-rerank"
                assert captured[0]["trace_id"] == "trace-rerank-sync"
                assert captured[0]["body"]["num_retries"] == 0
                assert captured[0]["body"]["top_n"] == 2
                assert captured[0]["body"]["return_documents"] is False
            finally:
                trace_id_var.reset(token)

    async def test_reranker_restores_original_order_propagates_trace_and_sets_zero_retries(self) -> None:
        captured: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append(
                {
                    "url": str(request.url),
                    "auth": request.headers.get("authorization"),
                    "trace_id": request.headers.get("x-trace-id"),
                    "timeout": request.extensions.get("timeout"),
                    "body": body,
                }
            )
            # Cohere-compatible response sorted descending by relevance_score.
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 2, "relevance_score": 1.0},
                        {"index": 0, "relevance_score": 0.42},
                        {"index": 1, "relevance_score": 0.0},
                    ]
                },
            )

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        token = trace_id_var.set("trace-rerank-1234")
        try:
            reranker = LiteLLMReranker(
                base_url="http://mock-litellm:4000/v1",
                api_key="sk-rerank",
                model="ops-rerank",
                http_async_client=async_client,
            )
            docs = ["doc-0", "doc-1", "doc-2"]
            async_scores = await reranker.ascore("회식비 한도", docs)

            assert async_scores == pytest.approx([0.42, 0.0, 1.0])
            assert len(captured) == 1
            req = captured[0]
            assert req["url"] == "http://mock-litellm:4000/v1/rerank"
            assert req["auth"] == "Bearer sk-rerank"
            assert req["trace_id"] == "trace-rerank-1234"
            assert req["body"]["model"] == "ops-rerank"
            assert req["body"]["num_retries"] == 0
            assert req["body"]["top_n"] == 3
            assert req["body"]["return_documents"] is False
            assert req["timeout"] is not None
            assert req["timeout"]["connect"] == 2.0
            assert req["timeout"]["read"] == 8.0
        finally:
            trace_id_var.reset(token)
            await async_client.aclose()

    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"results": [{"index": 0, "relevance_score": -0.01}, {"index": 1, "relevance_score": 0.5}]},
            {"results": [{"index": 0, "relevance_score": 1.01}, {"index": 1, "relevance_score": 0.5}]},
            {"results": [{"index": 0, "relevance_score": 4.25}, {"index": 1, "relevance_score": -2.1}]},
            {"results": [{"index": 0, "relevance_score": True}, {"index": 1, "relevance_score": 0.5}]},
            {"results": [{"index": 0, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}]},
            {"results": [{"index": 0, "relevance_score": 0.8}, {"index": 2, "relevance_score": 0.2}]},
            {"results": [{"index": True, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}]},
            {"results": [{"index": -1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}]},
            {"results": [{"index": 0, "relevance_score": 0.8}]},
            {"results": "not-a-list"},
        ],
    )
    async def test_reranker_fails_closed_on_sigmoid_or_schema_violations(self, bad_payload: dict[str, Any]) -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=bad_payload)))
        try:
            reranker = LiteLLMReranker(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client,
            )
            with pytest.raises(MLServiceUnavailableError):
                await reranker.ascore("q", ["doc-a", "doc-b"])
        finally:
            await client.aclose()

    @pytest.mark.parametrize(
        "raw_text",
        [
            '{"results":[{"index":0,"relevance_score":NaN}]}',
            '{"results":[{"index":0,"relevance_score":Infinity}]}',
            '{"results":[{"index":0,"relevance_score":-Infinity}]}',
            "not-json",
        ],
    )
    async def test_reranker_fails_closed_on_non_finite_or_invalid_json(self, raw_text: str) -> None:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=raw_text.encode("utf-8")))
        )
        try:
            reranker = LiteLLMReranker(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client,
            )
            with pytest.raises(MLServiceUnavailableError):
                await reranker.ascore("q", ["only-doc"])
        finally:
            await client.aclose()

    async def test_reranker_fails_closed_on_http_5xx_and_timeout_without_retry(self) -> None:
        attempts = 0

        def error_503(_req: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(503, text="infinity down")

        client_503 = httpx.AsyncClient(transport=httpx.MockTransport(error_503))
        try:
            reranker = LiteLLMReranker(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client_503,
            )
            with pytest.raises(MLServiceUnavailableError, match="HTTP 503"):
                await reranker.ascore("q", ["doc-a"])
            assert attempts == 1
        finally:
            await client_503.aclose()

        def timeout_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=req)

        client_timeout = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
        try:
            reranker = LiteLLMReranker(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client_timeout,
            )
            with pytest.raises(MLServiceUnavailableError, match="timed out"):
                await reranker.ascore("q", ["doc-a"])
        finally:
            await client_timeout.aclose()


class TestLiteLLMEmbeddings:
    async def test_embeddings_empty_input_async_makes_zero_http_calls(self) -> None:
        def forbid_handler(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("HTTP request must not be issued for empty input")

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(forbid_handler))
        try:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=async_client,
            )
            assert await emb.aembed_documents([]) == []
        finally:
            await async_client.aclose()

    def test_embeddings_sync_methods_and_empty_input(self) -> None:
        seen_bodies: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            inputs: list[str] = body["input"]
            data = [
                {"index": idx, "embedding": _unit_vector(float(int(text.split("-")[-1]) + 1))}
                for idx, text in enumerate(inputs)
            ]
            return httpx.Response(200, json={"data": data})

        with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000/v1",
                api_key="sk-embed",
                embed_batch_size=16,
                http_client=sync_client,
            )
            assert emb.embed_documents([]) == []
            assert seen_bodies == []

            sync_vecs = emb.embed_documents(["chunk-0", "chunk-1"])
            assert len(sync_vecs) == 2
            assert all(len(v) == EMBEDDING_DIMENSION for v in sync_vecs)
            sync_q = emb.embed_query("chunk-2")
            assert sync_q[0] == pytest.approx(3.0 / math.sqrt(EMBEDDING_DIMENSION))
            assert all(b["num_retries"] == 0 for b in seen_bodies)

    async def test_embeddings_micro_batches_by_16_restores_index_sets_zero_retries_and_propagates_trace(self) -> None:
        batch_sizes: list[int] = []
        seen_traces: list[str | None] = []
        seen_retries: list[Any] = []
        seen_timeouts: list[dict[str, Any] | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            inputs: list[str] = body["input"]
            batch_sizes.append(len(inputs))
            seen_traces.append(request.headers.get("x-trace-id"))
            seen_retries.append(body.get("num_retries"))
            seen_timeouts.append(request.extensions.get("timeout"))
            assert str(request.url) == "http://mock-litellm:4000/v1/embeddings"
            assert request.headers.get("authorization") == "Bearer sk-embed"
            assert body["model"] == "ops-embed"

            # Return reversed index order to verify order restoration.
            data = [
                {"index": idx, "embedding": _unit_vector(float(int(text.split("-")[-1]) + 1))}
                for idx, text in reversed(list(enumerate(inputs)))
            ]
            return httpx.Response(200, json={"data": data})

        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        token = trace_id_var.set("trace-embed-5678")
        try:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000",
                api_key="sk-embed",
                embed_batch_size=16,
                http_async_client=async_client,
            )
            docs = [f"chunk-{i}" for i in range(35)]
            vecs = await emb.aembed_documents(docs)
            assert len(vecs) == 35
            assert all(len(v) == EMBEDDING_DIMENSION for v in vecs)
            assert vecs[0][0] == pytest.approx(1.0 / math.sqrt(EMBEDDING_DIMENSION))
            assert vecs[34][0] == pytest.approx(35.0 / math.sqrt(EMBEDDING_DIMENSION))
            assert batch_sizes == [16, 16, 3]
            assert seen_retries == [0, 0, 0]
            assert seen_traces == ["trace-embed-5678"] * 3
            assert all(t is not None and t["connect"] == 2.0 and t["read"] == 30.0 for t in seen_timeouts)

            qvec = await emb.aembed_query("chunk-7")
            assert len(qvec) == EMBEDDING_DIMENSION
            assert qvec[0] == pytest.approx(8.0 / math.sqrt(EMBEDDING_DIMENSION))
            assert seen_timeouts[-1] is not None
            assert seen_timeouts[-1]["connect"] == 2.0
            assert seen_timeouts[-1]["read"] == 4.0
        finally:
            trace_id_var.reset(token)
            await async_client.aclose()

    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"data": [{"index": 0, "embedding": [0.1] * 512}]},
            {"data": [{"index": 0, "embedding": [0.1] * (EMBEDDING_DIMENSION - 1) + [True]}]},
            {"data": [{"index": 0, "embedding": _unit_vector(1.0)}, {"index": 1, "embedding": _unit_vector(2.0)}]},
            {"data": [{"index": 5, "embedding": _unit_vector(1.0)}]},
            {"data": "invalid"},
        ],
    )
    async def test_embeddings_rejects_wrong_dimension_and_invalid_schema(self, bad_payload: dict[str, Any]) -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=bad_payload)))
        try:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client,
            )
            with pytest.raises(MLServiceUnavailableError):
                await emb.aembed_query("hello")
        finally:
            await client.aclose()

    @pytest.mark.parametrize("bad_token", ["NaN", "Infinity", "-Infinity"])
    async def test_embeddings_rejects_non_finite_values(self, bad_token: str) -> None:
        vec_str = ", ".join(["0.0"] * (EMBEDDING_DIMENSION - 1) + [bad_token])
        raw = f'{{"data": [{{"index": 0, "embedding": [{vec_str}]}}]}}'
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=raw.encode("utf-8")))
        )
        try:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client,
            )
            with pytest.raises(MLServiceUnavailableError, match="Non-finite"):
                await emb.aembed_query("hello")
        finally:
            await client.aclose()

    async def test_embeddings_fails_closed_on_5xx_and_connect_error(self) -> None:
        client_500 = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="upstream failed"))
        )
        try:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client_500,
            )
            with pytest.raises(MLServiceUnavailableError, match="HTTP 500"):
                await emb.aembed_documents(["a"])
        finally:
            await client_500.aclose()

        def connect_err(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=req)

        client_conn = httpx.AsyncClient(transport=httpx.MockTransport(connect_err))
        try:
            emb = LiteLLMEmbeddings(
                base_url="http://mock-litellm:4000",
                api_key="sk-test",
                http_async_client=client_conn,
            )
            with pytest.raises(MLServiceUnavailableError, match="connection refused"):
                await emb.aembed_query("a")
        finally:
            await client_conn.aclose()

    @pytest.mark.parametrize("status_code", [302, 204])
    async def test_ml_clients_fail_closed_with_http_status_on_non_200_responses(self, status_code: int) -> None:
        def non_200_handler(_req: httpx.Request) -> httpx.Response:
            headers = {"Location": "http://169.254.169.254/latest/meta-data/"} if status_code == 302 else {}
            if status_code == 204:
                return httpx.Response(status_code, headers=headers)
            return httpx.Response(status_code, headers=headers, json={"data": [], "results": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(non_200_handler)) as client:
            emb = LiteLLMEmbeddings(base_url="http://mock-litellm:4000", api_key="sk-test", http_async_client=client)
            with pytest.raises(MLServiceUnavailableError, match=f"HTTP {status_code}"):
                await emb.aembed_query("hello")

            rr = LiteLLMReranker(base_url="http://mock-litellm:4000", api_key="sk-test", http_async_client=client)
            with pytest.raises(MLServiceUnavailableError, match=f"HTTP {status_code}"):
                await rr.ascore("hello", ["doc-1"])

    async def test_ml_clients_fail_closed_on_malformed_or_blank_url_and_empty_timeout_message(self) -> None:
        # Malformed URL triggers httpx.InvalidURL (not a subclass of httpx.HTTPError) -> must Fail-Closed.
        async with LiteLLMEmbeddings(base_url="http://[::1", api_key="sk-test") as emb:
            with pytest.raises(MLServiceUnavailableError, match="InvalidURL"):
                await emb.aembed_query("q")
        with LiteLLMEmbeddings(base_url="http://[::1", api_key="sk-test") as emb:
            with pytest.raises(MLServiceUnavailableError, match="InvalidURL"):
                emb.embed_query("q")
        async with LiteLLMReranker(base_url="http://[::1", api_key="sk-test") as rr:
            with pytest.raises(MLServiceUnavailableError, match="InvalidURL"):
                await rr.ascore("q", ["d1"])
        with LiteLLMReranker(base_url="http://[::1", api_key="sk-test") as rr:
            with pytest.raises(MLServiceUnavailableError, match="InvalidURL"):
                rr.score("q", ["d1"])

        for blank in ("", "   ", "/v1"):
            async with LiteLLMEmbeddings(base_url=blank, api_key="sk-test") as emb:
                with pytest.raises(MLServiceUnavailableError, match="LITELLM_ML_BASE_URL"):
                    await emb.aembed_query("q")
            async with LiteLLMReranker(base_url=blank, api_key="sk-test") as rr:
                with pytest.raises(MLServiceUnavailableError, match="LITELLM_ML_BASE_URL"):
                    await rr.ascore("q", ["d1"])

        # Empty-message ReadTimeout (as raised by httpcore) must preserve exception type name.
        def blank_timeout(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("", request=req)

        async with httpx.AsyncClient(transport=httpx.MockTransport(blank_timeout)) as client:
            emb = LiteLLMEmbeddings(base_url="http://mock-litellm:4000", api_key="sk-test", http_async_client=client)
            with pytest.raises(MLServiceUnavailableError, match="ReadTimeout"):
                await emb.aembed_query("q")
            rr = LiteLLMReranker(base_url="http://mock-litellm:4000", api_key="sk-test", http_async_client=client)
            with pytest.raises(MLServiceUnavailableError, match="ReadTimeout"):
                await rr.ascore("q", ["d1"])

    def test_ml_clients_reject_invalid_constructor_parameters_and_strip_blank_trace_id(self) -> None:
        with pytest.raises(ValueError, match="embed_batch_size"):
            LiteLLMEmbeddings(base_url="http://mock:4000", api_key="k", embed_batch_size=0)
        with pytest.raises(ValueError, match="dimension"):
            LiteLLMEmbeddings(base_url="http://mock:4000", api_key="k", dimension=0)
        with pytest.raises(ValueError, match="connect_timeout_sec"):
            LiteLLMEmbeddings(base_url="http://mock:4000", api_key="k", connect_timeout_sec=0.0)
        with pytest.raises(ValueError, match="query_timeout_sec"):
            LiteLLMEmbeddings(base_url="http://mock:4000", api_key="k", query_timeout_sec=float("nan"))
        with pytest.raises(ValueError, match="read_timeout_sec"):
            LiteLLMReranker(base_url="http://mock:4000", api_key="k", read_timeout_sec=-1.0)

        seen_headers: list[dict[str, str]] = []

        def capture(req: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(req.headers))
            return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]})

        with httpx.Client(transport=httpx.MockTransport(capture)) as client:
            token = trace_id_var.set("   ")
            try:
                rr = LiteLLMReranker(base_url="http://mock:4000", api_key="k", http_client=client)
                assert rr.score("q", ["d"]) == pytest.approx([0.5])
            finally:
                trace_id_var.reset(token)
        assert "x-trace-id" not in {k.lower() for k in seen_headers[0]}


class TestInfinityPrepAndGateHelpers:
    def test_prepare_infinity_is_ready_cache_requires_external_data_and_config(self, tmp_path: Path) -> None:
        from scripts.prepare_infinity_onnx import QUANTIZED_CACHE_SCHEMA_VERSION, _is_ready_cache

        model_dir = tmp_path / "bge-m3"
        model_dir.mkdir()
        (model_dir / "model.onnx").write_bytes(b"onnx-header")
        (model_dir / "model.onnx.data").write_bytes(b"tensor-weights")
        (model_dir / "config.json").write_text('{"model_type":"xlm-roberta"}', encoding="utf-8")
        marker = {
            "schema_version": QUANTIZED_CACHE_SCHEMA_VERSION,
            "model_name": "BAAI/bge-m3",
            "task": "embedding",
            "arch": "arm64",
            "file_name": "model.onnx",
            "files": ["model.onnx", "model.onnx.data"],
        }
        (model_dir / ".quantized_ready").write_text(json.dumps(marker), encoding="utf-8")

        assert _is_ready_cache(model_dir, model_name="BAAI/bge-m3", arch="arm64", task="embedding") is True
        assert _is_ready_cache(model_dir, model_name="BAAI/bge-m3", arch="avx2", task="embedding") is False
        assert _is_ready_cache(model_dir, model_name="BAAI/bge-m3", arch="arm64", task="reranker") is False

        # Deleting external tensor file must invalidate readiness even if model.onnx & marker remain.
        (model_dir / "model.onnx.data").unlink()
        assert _is_ready_cache(model_dir, model_name="BAAI/bge-m3", arch="arm64", task="embedding") is False

        # Zero-byte external tensor file must also fail readiness.
        (model_dir / "model.onnx.data").write_bytes(b"")
        assert _is_ready_cache(model_dir, model_name="BAAI/bge-m3", arch="arm64", task="embedding") is False

        # Restoring weights but removing config.json must fail readiness.
        (model_dir / "model.onnx.data").write_bytes(b"tensor-weights")
        (model_dir / "config.json").unlink()
        assert _is_ready_cache(model_dir, model_name="BAAI/bge-m3", arch="arm64", task="embedding") is False

    def test_extract_indexed_items_enforces_explicit_index_for_rerank_and_allows_implicit_for_embeddings(
        self,
    ) -> None:
        # 1. Rerank (allow_implicit_index=False): omitted index MUST fail closed with MLServiceUnavailableError
        rerank_missing_index = {"results": [{"relevance_score": 0.9}, {"index": 1, "relevance_score": 0.4}]}
        with pytest.raises(MLServiceUnavailableError, match="invalid index"):
            _extract_indexed_items(
                rerank_missing_index,
                list_key="results",
                expected_count=2,
                label="Rerank",
                allow_implicit_index=False,
            )

        # 2. Embeddings (allow_implicit_index=True): omitted index falls back cleanly to positional order
        embed_implicit = {"data": [{"embedding": [0.1, 0.2]}, {"embedding": [0.3, 0.4]}]}
        ordered = _extract_indexed_items(
            embed_implicit,
            list_key="data",
            expected_count=2,
            label="Embeddings",
            allow_implicit_index=True,
        )
        assert ordered == [{"embedding": [0.1, 0.2]}, {"embedding": [0.3, 0.4]}]

        # Explicit out-of-order indices still reorder identically in both modes
        reordered = _extract_indexed_items(
            {"results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]},
            list_key="results",
            expected_count=2,
            label="Rerank",
            allow_implicit_index=False,
        )
        assert [item["relevance_score"] for item in reordered] == [0.1, 0.9]
