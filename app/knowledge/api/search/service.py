from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pgvector import HalfVector
from psycopg_pool import AsyncConnectionPool

from app.knowledge.api.core.errors import EvalSearchModeDisabledError
from app.knowledge.api.search.repository import (
    DEFAULT_DB_STATEMENT_TIMEOUT_MS,
    fetch_hybrid_rrf_candidates,
    fetch_lexical_rrf_candidates,
    fetch_vector_candidates,
)
from app.knowledge.common.ml_client import EmbeddingsProtocol, MLServiceUnavailableError, RerankerProtocol
from app.knowledge.common.tokenizer import build_tsquery, extract_bigm_patterns
from app.shared.contracts.enums import RetrievalSignal, SearchMode, SourceType
from app.shared.contracts.retrieval import SearchItem, SearchRequest, SearchResponse

DEFAULT_SEARCH_TIMEOUT_SEC = 14.5
DEFAULT_RERANK_MIN_REMAINING_SEC = 1.0


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: UUID
    source_id: str
    doc_key: str
    source_type: SourceType
    source_key: str
    source_version: int
    chunk_index: int
    title: str
    section_title: str
    content: str
    content_hash: str
    score: float
    rrf_score: float = 0.0
    channel_ranks: dict[str, int] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalResult:
    query: str
    mode: SearchMode
    items: list[RetrievedChunk]
    abstained: bool
    signal: RetrievalSignal

    @classmethod
    def abstained_empty(cls, query: str, mode: SearchMode) -> RetrievalResult:
        return cls(
            query=query,
            mode=mode,
            items=[],
            abstained=True,
            signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS,
        )

    @classmethod
    def from_items(cls, query: str, mode: SearchMode, items: list[RetrievedChunk]) -> RetrievalResult:
        abstained = len(items) == 0
        return cls(
            query=query,
            mode=mode,
            items=items,
            abstained=abstained,
            signal=RetrievalSignal.NO_RELEVANT_DOCUMENTS if abstained else RetrievalSignal.OK,
        )


def apply_rerank_cutoff(
    candidates: Sequence[RetrievedChunk],
    scores: Sequence[float],
    *,
    threshold: float = 0.35,
    top_k: int = 5,
) -> tuple[list[RetrievedChunk], bool]:
    if len(candidates) != len(scores):
        raise ValueError(f"Candidate/score length mismatch: {len(candidates)} != {len(scores)}")
    if top_k <= 0 or not candidates:
        return [], True

    kept: list[RetrievedChunk] = []
    for candidate, raw_score in zip(candidates, scores, strict=True):
        score = float(raw_score)
        if math.isfinite(score) and score >= threshold:
            kept.append(replace(candidate, score=score))

    kept.sort(key=lambda item: (-item.score, -item.rrf_score, item.chunk_id))
    kept = kept[:top_k]
    return kept, (len(kept) == 0)


def format_source_id_and_doc_key(
    *,
    source_type: str,
    source_key: str,
    source_version: int,
    chunk_index: int,
    metadata: dict[str, Any],
    section_title: str,
    doc_title: str | None = None,
) -> tuple[str, str, str]:
    if source_type == SourceType.POLICY_DOC:
        doc_code = str(metadata.get("doc_code") or source_key)
        source_id = f"policy:{doc_code}:v{source_version}#c{chunk_index}"
        doc_key = f"policy:{doc_code}"
        title = str(doc_title or section_title or doc_code)
        return source_id, doc_key, title

    source_id = f"post:{source_key}:v{source_version}#c{chunk_index}"
    doc_key = f"post:{source_key}"
    title = str(doc_title or section_title or f"post:{source_key}")
    return source_id, doc_key, title


def row_to_retrieved_chunk(
    row: Mapping[str, Any],
    *,
    score: float,
    rrf_score: float = 0.0,
) -> RetrievedChunk:
    metadata = row.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    raw_id = row["id"]
    chunk_id = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
    source_type = str(row["source_type"])
    source_key = str(row["source_key"])
    source_version = int(row["source_version"])
    chunk_index = int(row["chunk_index"])
    raw_doc_title = row.get("doc_title")
    doc_title = str(raw_doc_title) if raw_doc_title is not None else None
    section_title = str(row.get("section_title") or "")
    source_id, doc_key, title = format_source_id_and_doc_key(
        source_type=source_type,
        source_key=source_key,
        source_version=source_version,
        chunk_index=chunk_index,
        metadata=metadata,
        section_title=section_title,
        doc_title=doc_title,
    )

    channel_ranks: dict[str, int] = {}
    for key, col in (("dense", "dense_rank"), ("fts", "fts_rank"), ("bigm", "bigm_rank")):
        val = row.get(col)
        if val is not None:
            channel_ranks[key] = int(val)

    return RetrievedChunk(
        chunk_id=chunk_id,
        source_id=source_id,
        doc_key=doc_key,
        source_type=SourceType(source_type),
        source_key=source_key,
        source_version=source_version,
        chunk_index=chunk_index,
        title=title,
        section_title=section_title,
        content=str(row["content"]),
        content_hash=str(row["content_hash"]),
        score=float(score),
        rrf_score=float(rrf_score),
        channel_ranks=channel_ranks,
        metadata=metadata,
    )


def filter_vector_candidates(
    rows: Sequence[Mapping[str, Any]],
    *,
    threshold: float,
    top_k: int,
) -> list[RetrievedChunk]:
    if top_k <= 0 or not rows:
        return []

    items: list[RetrievedChunk] = []
    for idx, row in enumerate(rows, start=1):
        sim = float(row["cosine_sim"])
        if not (math.isfinite(sim) and sim >= threshold):
            continue
        row_with_rank = dict(row)
        row_with_rank["dense_rank"] = idx
        items.append(row_to_retrieved_chunk(row_with_rank, score=sim))
        if len(items) >= top_k:
            break
    return items


def _tokenize_query(query: str) -> tuple[str, list[str]]:
    return build_tsquery(query), extract_bigm_patterns(query)


@runtime_checkable
class HybridRetriever(Protocol):
    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        mode: SearchMode = SearchMode.HYBRID_RERANK,
    ) -> RetrievalResult: ...


class PostgresHybridRetriever:
    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[Any],
        embeddings: EmbeddingsProtocol,
        reranker: RerankerProtocol,
        rerank_top_k: int = 12,
        rerank_score_threshold: float = 0.35,
        vector_score_threshold: float = 0.35,
        rrf_k: int = 60,
        channel_limit: int = 20,
        search_timeout_sec: float = DEFAULT_SEARCH_TIMEOUT_SEC,
        rerank_min_remaining_sec: float = DEFAULT_RERANK_MIN_REMAINING_SEC,
        db_statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
    ) -> None:
        self._pool = pool
        self._embeddings = embeddings
        self._reranker = reranker
        self._rerank_top_k = max(1, rerank_top_k)
        self._rerank_score_threshold = rerank_score_threshold
        self._vector_score_threshold = vector_score_threshold
        self._rrf_k = rrf_k
        self._channel_limit = max(1, channel_limit)
        self._search_timeout_sec = search_timeout_sec
        self._rerank_min_remaining_sec = rerank_min_remaining_sec
        self._db_statement_timeout_ms = max(1, int(db_statement_timeout_ms))

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        mode: SearchMode = SearchMode.HYBRID_RERANK,
    ) -> RetrievalResult:
        if mode not in (SearchMode.VECTOR, SearchMode.LEXICAL, SearchMode.HYBRID_RERANK):
            raise ValueError(f"Unsupported search mode: {mode}")
        resolved_mode = SearchMode(mode)

        if not query or not query.strip() or top_k <= 0:
            return RetrievalResult.abstained_empty(query, resolved_mode)

        deadline = asyncio.get_running_loop().time() + self._search_timeout_sec
        try:
            async with asyncio.timeout(self._search_timeout_sec):
                if resolved_mode == SearchMode.VECTOR:
                    return await self._search_vector(query, top_k=top_k)
                if resolved_mode == SearchMode.LEXICAL:
                    return await self._search_lexical(query, top_k=top_k)
                return await self._search_hybrid_rerank(query, top_k=top_k, deadline=deadline)
        except TimeoutError as exc:
            raise MLServiceUnavailableError(
                f"Retrieval search exceeded {self._search_timeout_sec:.1f}s end-to-end deadline."
            ) from exc

    async def _search_vector(self, query: str, *, top_k: int) -> RetrievalResult:
        query_vec = HalfVector(await self._embeddings.aembed_query(query))
        fetch_limit = max(top_k, self._channel_limit)
        rows = await fetch_vector_candidates(
            self._pool,
            query_vec=query_vec,
            fetch_limit=fetch_limit,
            statement_timeout_ms=self._db_statement_timeout_ms,
        )

        items = filter_vector_candidates(
            rows,
            threshold=self._vector_score_threshold,
            top_k=top_k,
        )
        return RetrievalResult.from_items(query, SearchMode.VECTOR, items)

    async def _search_lexical(self, query: str, *, top_k: int) -> RetrievalResult:
        tsquery_str, bigm_patterns = await asyncio.to_thread(_tokenize_query, query)
        if not tsquery_str and not bigm_patterns:
            return RetrievalResult.abstained_empty(query, SearchMode.LEXICAL)

        rows = await fetch_lexical_rrf_candidates(
            self._pool,
            tsquery=tsquery_str,
            bigm_patterns=bigm_patterns,
            channel_limit=self._channel_limit,
            rrf_k=self._rrf_k,
            candidate_limit=top_k,
            statement_timeout_ms=self._db_statement_timeout_ms,
        )

        items = [
            row_to_retrieved_chunk(row, score=float(row["rrf_score"]), rrf_score=float(row["rrf_score"]))
            for row in rows
        ]
        return RetrievalResult.from_items(query, SearchMode.LEXICAL, items)

    async def _search_hybrid_rerank(
        self,
        query: str,
        *,
        top_k: int,
        deadline: float,
    ) -> RetrievalResult:
        raw_vec, (tsquery_str, bigm_patterns) = await asyncio.gather(
            self._embeddings.aembed_query(query),
            asyncio.to_thread(_tokenize_query, query),
        )
        query_vec = HalfVector(raw_vec)

        candidate_limit = max(self._rerank_top_k, top_k)
        rows = await fetch_hybrid_rrf_candidates(
            self._pool,
            query_vec=query_vec,
            tsquery=tsquery_str,
            bigm_patterns=bigm_patterns,
            channel_limit=self._channel_limit,
            rrf_k=self._rrf_k,
            candidate_limit=candidate_limit,
            statement_timeout_ms=self._db_statement_timeout_ms,
        )

        if not rows:
            return RetrievalResult.abstained_empty(query, SearchMode.HYBRID_RERANK)

        candidates = [
            row_to_retrieved_chunk(row, score=float(row["rrf_score"]), rrf_score=float(row["rrf_score"]))
            for row in rows
        ]

        remaining_sec = deadline - asyncio.get_running_loop().time()
        if remaining_sec < self._rerank_min_remaining_sec:
            raise MLServiceUnavailableError(
                f"Insufficient retrieval budget remaining before rerank "
                f"({remaining_sec:.2f}s < {self._rerank_min_remaining_sec:.1f}s)."
            )

        rerank_scores = await self._reranker.ascore(query, [c.content for c in candidates])
        kept, _abstained = apply_rerank_cutoff(
            candidates,
            rerank_scores,
            threshold=self._rerank_score_threshold,
            top_k=top_k,
        )
        return RetrievalResult.from_items(query, SearchMode.HYBRID_RERANK, kept)


async def execute_search(
    payload: SearchRequest,
    *,
    allow_eval_search_mode: bool,
    resolve_retriever: Callable[[], HybridRetriever],
) -> SearchResponse:
    if not allow_eval_search_mode and payload.mode != SearchMode.HYBRID_RERANK:
        raise EvalSearchModeDisabledError(
            f"Search mode '{payload.mode}' is disabled when ALLOW_EVAL_SEARCH_MODE=false. Use 'hybrid_rerank'."
        )

    retriever_instance = resolve_retriever()
    result = await retriever_instance.search(payload.query, top_k=payload.top_k, mode=payload.mode)
    return SearchResponse(
        query=result.query,
        mode=result.mode,
        abstained=result.abstained,
        signal=result.signal,
        items=[SearchItem.model_validate(item) for item in result.items],
    )
