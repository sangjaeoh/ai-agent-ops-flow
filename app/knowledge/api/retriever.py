from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable

from pgvector import Vector
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.knowledge.common.ml_client import EmbeddingsProtocol, MLServiceUnavailableError, RerankerProtocol
from app.knowledge.common.tokenizer import build_tsquery, extract_bigm_patterns
from app.shared.contracts.enums import RetrievalSignal, SearchMode, SourceType

DEFAULT_SEARCH_TIMEOUT_SEC = 14.5
DEFAULT_RERANK_MIN_REMAINING_SEC = 1.0
DEFAULT_DB_STATEMENT_TIMEOUT_MS = 3000


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    source_id: str
    doc_key: str
    source_type: SourceType
    source_record_id: int
    source_version: int
    chunk_index: int
    title: str
    section_title: str
    content: str
    score: float
    source_key: str = ""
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
    """리랭커 sigmoid 점수를 반영하고, 비정상·임계값 미만 항목을 제외한 뒤 내림차순으로 상위 top_k개를 반환한다."""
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
    source_record_id: int,
    source_version: int,
    chunk_index: int,
    metadata: dict[str, Any],
    section_title: str,
    source_key: str | None = None,
) -> tuple[str, str, str]:
    """출처 인용과 벤치마크 매칭에 쓰는 `(source_id, doc_key, title)` 튜플을 생성한다."""
    if source_type == SourceType.POLICY_DOC:
        doc_code = str(metadata.get("doc_code") or source_key or source_record_id)
        source_id = f"policy:{doc_code}:v{source_version}#c{chunk_index}"
        doc_key = f"policy:{doc_code}"
        title = str(metadata.get("title") or section_title or doc_code)
        return source_id, doc_key, title

    seed_key = metadata.get("seed_key")
    source_id = f"post:{source_record_id}:v{source_version}#c{chunk_index}"
    doc_key = f"post:{seed_key}" if seed_key else f"post:{source_record_id}"
    title = str(metadata.get("title") or section_title or f"post:{source_record_id}")
    return source_id, doc_key, title


def _build_lexical_ctes(*, has_fts: bool, has_bigm: bool) -> tuple[str, str]:
    """하이브리드·어휘 검색에서 공통으로 쓰는 FTS GIN과 pg_bigm GIN CTE SQL을 생성한다."""
    fts_cte = (
        """
        fts_raw AS (
            SELECT id,
                   ts_rank_cd(tsv_content, to_tsquery('simple', %(tsquery)s)) AS fts_rank
            FROM knowledge.rag_chunks
            WHERE is_active = TRUE
              AND tsv_content @@ to_tsquery('simple', %(tsquery)s)
            ORDER BY fts_rank DESC, id ASC
            LIMIT %(channel_limit)s
        ),
        fts AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY fts_rank DESC, id ASC) AS rnk
            FROM fts_raw
        )
        """
        if has_fts
        else """
        fts AS (
            SELECT id, 1::bigint AS rnk
            FROM knowledge.rag_chunks
            WHERE FALSE
        )
        """
    )

    bigm_cte = (
        """
        bigm_raw AS (
            SELECT id,
                   (
                       SELECT COUNT(*)
                       FROM unnest(%(bigm_patterns)s::text[]) AS pat
                       WHERE LOWER(knowledge.rag_chunks.content) LIKE pat
                   ) AS bigm_hits
            FROM knowledge.rag_chunks
            WHERE is_active = TRUE
              AND LOWER(content) LIKE ANY (%(bigm_patterns)s::text[])
            ORDER BY bigm_hits DESC, id ASC
            LIMIT %(channel_limit)s
        ),
        bigm AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY bigm_hits DESC, id ASC) AS rnk
            FROM bigm_raw
        )
        """
        if has_bigm
        else """
        bigm AS (
            SELECT id, 1::bigint AS rnk
            FROM knowledge.rag_chunks
            WHERE FALSE
        )
        """
    )
    return fts_cte, bigm_cte


def build_hybrid_rrf_sql(*, has_fts: bool, has_bigm: bool) -> str:
    """`knowledge.rag_chunks` 대상 3채널(부분 HNSW, FTS GIN, pg_bigm GIN) RRF SQL을 생성한다."""
    fts_cte, bigm_cte = _build_lexical_ctes(has_fts=has_fts, has_bigm=has_bigm)

    return """
        WITH dense_raw AS (
            SELECT id,
                   (1.0 - (embedding <=> %(query_vec)s::vector)) AS cosine_sim
            FROM knowledge.rag_chunks
            WHERE is_active = TRUE
            ORDER BY embedding <=> %(query_vec)s::vector ASC
            LIMIT %(channel_limit)s
        ),
        dense AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY cosine_sim DESC, id ASC) AS rnk
            FROM dense_raw
        ),
        __FTS_CTE__,
        __BIGM_CTE__,
        rrf AS (
            SELECT COALESCE(d.id, f.id, b.id) AS id,
                   (
                       COALESCE(1.0 / (%(rrf_k)s + d.rnk), 0.0)
                       + COALESCE(1.0 / (%(rrf_k)s + f.rnk), 0.0)
                       + COALESCE(1.0 / (%(rrf_k)s + b.rnk), 0.0)
                   ) AS rrf_score,
                   d.rnk AS dense_rank,
                   f.rnk AS fts_rank,
                   b.rnk AS bigm_rank
            FROM dense d
            FULL OUTER JOIN fts f ON d.id = f.id
            FULL OUTER JOIN bigm b ON COALESCE(d.id, f.id) = b.id
        )
        SELECT c.id,
               c.source_type,
               c.source_key,
               c.source_record_id,
               c.source_version,
               c.chunk_index,
               c.section_title,
               c.content,
               c.metadata,
               r.rrf_score,
               r.dense_rank,
               r.fts_rank,
               r.bigm_rank
        FROM rrf r
        JOIN knowledge.rag_chunks c ON c.id = r.id
        WHERE c.is_active = TRUE
        ORDER BY r.rrf_score DESC, c.id ASC
        LIMIT %(candidate_limit)s
    """.replace("__FTS_CTE__", fts_cte).replace("__BIGM_CTE__", bigm_cte)


def build_lexical_rrf_sql(*, has_fts: bool, has_bigm: bool) -> str:
    """`knowledge.rag_chunks` 대상 2채널 어휘 전용(FTS GIN, pg_bigm GIN) RRF SQL을 생성한다."""
    fts_cte, bigm_cte = _build_lexical_ctes(has_fts=has_fts, has_bigm=has_bigm)

    return """
        WITH __FTS_CTE__,
        __BIGM_CTE__,
        rrf AS (
            SELECT COALESCE(f.id, b.id) AS id,
                   (
                       COALESCE(1.0 / (%(rrf_k)s + f.rnk), 0.0)
                       + COALESCE(1.0 / (%(rrf_k)s + b.rnk), 0.0)
                   ) AS rrf_score,
                   f.rnk AS fts_rank,
                   b.rnk AS bigm_rank
            FROM fts f
            FULL OUTER JOIN bigm b ON f.id = b.id
        )
        SELECT c.id,
               c.source_type,
               c.source_key,
               c.source_record_id,
               c.source_version,
               c.chunk_index,
               c.section_title,
               c.content,
               c.metadata,
               r.rrf_score,
               NULL::bigint AS dense_rank,
               r.fts_rank,
               r.bigm_rank
        FROM rrf r
        JOIN knowledge.rag_chunks c ON c.id = r.id
        WHERE c.is_active = TRUE
        ORDER BY r.rrf_score DESC, c.id ASC
        LIMIT %(candidate_limit)s
    """.replace("__FTS_CTE__", fts_cte).replace("__BIGM_CTE__", bigm_cte)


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
    """PostgreSQL 17 기반 2단계 하이브리드 검색기. 3채널 부분 인덱스 RRF 후 크로스 인코더 리랭크 컷오프를 적용한다."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool,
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
        timeout_ms = max(1, int(db_statement_timeout_ms))
        self._statement_timeout_sql = f"SET LOCAL statement_timeout = '{timeout_ms}ms'"

    def _row_to_chunk(self, row: dict[str, Any], *, score: float, rrf_score: float = 0.0) -> RetrievedChunk:
        metadata = row.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        source_type = str(row["source_type"])
        source_key = str(row["source_key"])
        source_record_id = int(row["source_record_id"])
        source_version = int(row["source_version"])
        chunk_index = int(row["chunk_index"])
        section_title = str(row.get("section_title") or "")
        source_id, doc_key, title = format_source_id_and_doc_key(
            source_type=source_type,
            source_record_id=source_record_id,
            source_version=source_version,
            chunk_index=chunk_index,
            metadata=metadata,
            section_title=section_title,
            source_key=source_key,
        )

        channel_ranks: dict[str, int] = {}
        for key, col in (("dense", "dense_rank"), ("fts", "fts_rank"), ("bigm", "bigm_rank")):
            val = row.get(col)
            if val is not None:
                channel_ranks[key] = int(val)

        return RetrievedChunk(
            chunk_id=int(row["id"]),
            source_id=source_id,
            doc_key=doc_key,
            source_type=SourceType(source_type),
            source_key=source_key,
            source_record_id=source_record_id,
            source_version=source_version,
            chunk_index=chunk_index,
            title=title,
            section_title=section_title,
            content=str(row["content"]),
            score=float(score),
            rrf_score=float(rrf_score),
            channel_ranks=channel_ranks,
            metadata=metadata,
        )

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
        query_vec = Vector(await self._embeddings.aembed_query(query))
        fetch_limit = max(top_k, self._channel_limit)

        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(self._statement_timeout_sql)
            await cur.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
            await cur.execute(
                """
                SELECT id,
                       source_type,
                       source_key,
                       source_record_id,
                       source_version,
                       chunk_index,
                       section_title,
                       content,
                       metadata,
                       (1.0 - (embedding <=> %(query_vec)s::vector)) AS cosine_sim
                FROM knowledge.rag_chunks
                WHERE is_active = TRUE
                ORDER BY embedding <=> %(query_vec)s::vector ASC
                LIMIT %(limit)s
                """,
                {"query_vec": query_vec, "limit": fetch_limit},
            )
            rows = await cur.fetchall()

        items: list[RetrievedChunk] = []
        for idx, row in enumerate(rows, start=1):
            sim = float(row["cosine_sim"])
            if not (math.isfinite(sim) and sim >= self._vector_score_threshold):
                continue
            row_with_rank = dict(row)
            row_with_rank["dense_rank"] = idx
            items.append(self._row_to_chunk(row_with_rank, score=sim))
            if len(items) >= top_k:
                break

        return RetrievalResult.from_items(query, SearchMode.VECTOR, items)

    async def _search_lexical(self, query: str, *, top_k: int) -> RetrievalResult:
        tsquery_str, bigm_patterns = await asyncio.to_thread(_tokenize_query, query)
        if not tsquery_str and not bigm_patterns:
            return RetrievalResult.abstained_empty(query, SearchMode.LEXICAL)

        sql = build_lexical_rrf_sql(has_fts=bool(tsquery_str), has_bigm=bool(bigm_patterns))
        params: dict[str, Any] = {
            "tsquery": tsquery_str,
            "bigm_patterns": bigm_patterns,
            "channel_limit": self._channel_limit,
            "rrf_k": self._rrf_k,
            "candidate_limit": top_k,
        }

        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(self._statement_timeout_sql)
            await cur.execute(sql, params)
            rows = await cur.fetchall()

        items = [
            self._row_to_chunk(row, score=float(row["rrf_score"]), rrf_score=float(row["rrf_score"])) for row in rows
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
        query_vec = Vector(raw_vec)

        candidate_limit = max(self._rerank_top_k, top_k)
        sql = build_hybrid_rrf_sql(has_fts=bool(tsquery_str), has_bigm=bool(bigm_patterns))
        params: dict[str, Any] = {
            "query_vec": query_vec,
            "tsquery": tsquery_str,
            "bigm_patterns": bigm_patterns,
            "channel_limit": self._channel_limit,
            "rrf_k": self._rrf_k,
            "candidate_limit": candidate_limit,
        }

        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(self._statement_timeout_sql)
            await cur.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
            await cur.execute(sql, params)
            rows = await cur.fetchall()

        if not rows:
            return RetrievalResult.abstained_empty(query, SearchMode.HYBRID_RERANK)

        candidates = [
            self._row_to_chunk(row, score=float(row["rrf_score"]), rrf_score=float(row["rrf_score"])) for row in rows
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
