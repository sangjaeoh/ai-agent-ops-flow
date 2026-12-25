from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pgvector import HalfVector
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge.api.core.errors import EvalSearchModeDisabledError
from app.knowledge.api.search.repository import (
    DEFAULT_DB_STATEMENT_TIMEOUT_MS,
    DenseCandidate,
    configure_search_read_transaction,
    fetch_chunks_by_ids,
    fetch_dense_candidates,
    fetch_fts_candidates,
)
from app.knowledge.common.ml_client import EmbeddingsProtocol, MLServiceUnavailableError, RerankerProtocol
from app.knowledge.common.tokenizer import build_tsquery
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


@dataclass(frozen=True, slots=True)
class FusedCandidate:
    chunk_id: UUID
    rrf_score: float
    channel_ranks: dict[str, int]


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


def fuse_rrf_candidates(
    channel_rankings: Mapping[str, Sequence[UUID]],
    *,
    rrf_k: int = 60,
    candidate_limit: int = 12,
) -> list[FusedCandidate]:
    if candidate_limit <= 0 or rrf_k < 1:
        return []

    scores: dict[UUID, float] = {}
    ranks_by_id: dict[UUID, dict[str, int]] = {}
    for channel_name, chunk_ids in channel_rankings.items():
        seen_in_channel: set[UUID] = set()
        rank = 0
        for chunk_id in chunk_ids:
            if chunk_id in seen_in_channel:
                continue
            seen_in_channel.add(chunk_id)
            rank += 1
            scores[chunk_id] = scores.get(chunk_id, 0.0) + (1.0 / (rrf_k + rank))
            ranks_by_id.setdefault(chunk_id, {})[channel_name] = rank

    ordered_ids = sorted(scores, key=lambda cid: (-scores[cid], cid))[:candidate_limit]
    return [
        FusedCandidate(
            chunk_id=cid,
            rrf_score=scores[cid],
            channel_ranks=ranks_by_id[cid],
        )
        for cid in ordered_ids
    ]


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
    channel_ranks: Mapping[str, int] | None = None,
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

    resolved_ranks: dict[str, int] = {}
    if channel_ranks is not None:
        resolved_ranks = {str(k): int(v) for k, v in channel_ranks.items()}
    else:
        for key, col in (("dense", "dense_rank"), ("fts", "fts_rank")):
            val = row.get(col)
            if val is not None:
                resolved_ranks[key] = int(val)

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
        channel_ranks=resolved_ranks,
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
        items.append(row_to_retrieved_chunk(row, score=sim, channel_ranks={"dense": idx}))
        if len(items) >= top_k:
            break
    return items


def _tokenize_query(query: str) -> str:
    return build_tsquery(query)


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
        session_factory: async_sessionmaker[AsyncSession],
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
        self._session_factory = session_factory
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

        async with self._session_factory() as session, session.begin():
            await configure_search_read_transaction(
                session,
                statement_timeout_ms=self._db_statement_timeout_ms,
                enable_hnsw_iterative_scan=True,
            )
            dense_candidates = await fetch_dense_candidates(
                session,
                query_vec=query_vec,
                limit=fetch_limit,
            )
            ranked_kept: list[tuple[int, DenseCandidate]] = []
            for idx, cand in enumerate(dense_candidates, start=1):
                if math.isfinite(cand.cosine_sim) and cand.cosine_sim >= self._vector_score_threshold:
                    ranked_kept.append((idx, cand))
                    if len(ranked_kept) >= top_k:
                        break
            if not ranked_kept:
                return RetrievalResult.abstained_empty(query, SearchMode.VECTOR)
            hydrated_by_id = await fetch_chunks_by_ids(
                session,
                chunk_ids=[cand.chunk_id for _, cand in ranked_kept],
            )

        items = [
            row_to_retrieved_chunk(
                hydrated_by_id[cand.chunk_id],
                score=cand.cosine_sim,
                channel_ranks={"dense": dense_rank},
            )
            for dense_rank, cand in ranked_kept
            if cand.chunk_id in hydrated_by_id
        ]
        return RetrievalResult.from_items(query, SearchMode.VECTOR, items)

    async def _search_lexical(self, query: str, *, top_k: int) -> RetrievalResult:
        tsquery_str = await asyncio.to_thread(_tokenize_query, query)
        if not tsquery_str:
            return RetrievalResult.abstained_empty(query, SearchMode.LEXICAL)

        async with self._session_factory() as session, session.begin():
            await configure_search_read_transaction(
                session,
                statement_timeout_ms=self._db_statement_timeout_ms,
                enable_hnsw_iterative_scan=False,
            )
            fts_candidates = await fetch_fts_candidates(
                session,
                tsquery=tsquery_str,
                limit=self._channel_limit,
            )
            fused = fuse_rrf_candidates(
                {"fts": [c.chunk_id for c in fts_candidates]},
                rrf_k=self._rrf_k,
                candidate_limit=top_k,
            )
            if not fused:
                return RetrievalResult.abstained_empty(query, SearchMode.LEXICAL)
            hydrated_by_id = await fetch_chunks_by_ids(
                session,
                chunk_ids=[item.chunk_id for item in fused],
            )

        items = [
            row_to_retrieved_chunk(
                hydrated_by_id[item.chunk_id],
                score=item.rrf_score,
                rrf_score=item.rrf_score,
                channel_ranks=item.channel_ranks,
            )
            for item in fused
            if item.chunk_id in hydrated_by_id
        ]
        return RetrievalResult.from_items(query, SearchMode.LEXICAL, items)

    async def _search_hybrid_rerank(
        self,
        query: str,
        *,
        top_k: int,
        deadline: float,
    ) -> RetrievalResult:
        raw_vec, tsquery_str = await asyncio.gather(
            self._embeddings.aembed_query(query),
            asyncio.to_thread(_tokenize_query, query),
        )
        query_vec = HalfVector(raw_vec)
        candidate_limit = max(self._rerank_top_k, top_k)

        async with self._session_factory() as session, session.begin():
            await configure_search_read_transaction(
                session,
                statement_timeout_ms=self._db_statement_timeout_ms,
                enable_hnsw_iterative_scan=True,
            )
            dense_candidates = await fetch_dense_candidates(
                session,
                query_vec=query_vec,
                limit=self._channel_limit,
            )
            fts_candidates = (
                await fetch_fts_candidates(
                    session,
                    tsquery=tsquery_str,
                    limit=self._channel_limit,
                )
                if tsquery_str
                else []
            )
            fused = fuse_rrf_candidates(
                {
                    "dense": [c.chunk_id for c in dense_candidates],
                    "fts": [c.chunk_id for c in fts_candidates],
                },
                rrf_k=self._rrf_k,
                candidate_limit=candidate_limit,
            )
            if not fused:
                return RetrievalResult.abstained_empty(query, SearchMode.HYBRID_RERANK)
            hydrated_by_id = await fetch_chunks_by_ids(
                session,
                chunk_ids=[item.chunk_id for item in fused],
            )

        candidates = [
            row_to_retrieved_chunk(
                hydrated_by_id[item.chunk_id],
                score=item.rrf_score,
                rrf_score=item.rrf_score,
                channel_ranks=item.channel_ranks,
            )
            for item in fused
            if item.chunk_id in hydrated_by_id
        ]
        if not candidates:
            return RetrievalResult.abstained_empty(query, SearchMode.HYBRID_RERANK)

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
