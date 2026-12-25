from __future__ import annotations

from typing import Any

from pgvector import HalfVector
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

DEFAULT_DB_STATEMENT_TIMEOUT_MS = 3000


def _statement_timeout_sql(statement_timeout_ms: int) -> str:
    timeout_ms = max(1, int(statement_timeout_ms))
    return f"SET LOCAL statement_timeout = '{timeout_ms}ms'"


def _build_lexical_ctes(*, has_fts: bool, has_bigm: bool) -> tuple[str, str]:
    fts_cte = (
        """
        fts_raw AS (
            SELECT c.id,
                   ts_rank_cd(c.tsv_content, to_tsquery('simple', %(tsquery)s)) AS fts_rank
            FROM knowledge.rag_chunks AS c
            WHERE c.tsv_content @@ to_tsquery('simple', %(tsquery)s)
            ORDER BY fts_rank DESC, c.id ASC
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
            SELECT c.id,
                   (
                       SELECT COUNT(*)
                       FROM unnest(%(bigm_patterns)s::text[]) AS pat
                       WHERE LOWER(c.content) LIKE pat
                   ) AS bigm_hits
            FROM knowledge.rag_chunks AS c
            WHERE LOWER(c.content) LIKE ANY (%(bigm_patterns)s::text[])
            ORDER BY bigm_hits DESC, c.id ASC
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
    fts_cte, bigm_cte = _build_lexical_ctes(has_fts=has_fts, has_bigm=has_bigm)

    return """
        WITH dense_raw AS (
            SELECT c.id,
                   (1.0 - (c.embedding <=> %(query_vec)s::extensions.halfvec)) AS cosine_sim
            FROM knowledge.rag_chunks AS c
            ORDER BY c.embedding <=> %(query_vec)s::extensions.halfvec ASC
            LIMIT %(channel_limit)s
        ),
        dense AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY cosine_sim DESC, id ASC) AS rnk
            FROM dense_raw
            WHERE cosine_sim <> 'NaN'::float8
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
               d.source_type,
               d.source_key,
               d.serving_version AS source_version,
               c.chunk_index,
               d.title AS doc_title,
               c.section_title,
               c.content,
               c.content_hash,
               d.metadata,
               r.rrf_score,
               r.dense_rank,
               r.fts_rank,
               r.bigm_rank
        FROM rrf r
        JOIN knowledge.rag_chunks AS c ON c.id = r.id
        JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
        ORDER BY r.rrf_score DESC, c.id ASC
        LIMIT %(candidate_limit)s
    """.replace("__FTS_CTE__", fts_cte).replace("__BIGM_CTE__", bigm_cte)


def build_lexical_rrf_sql(*, has_fts: bool, has_bigm: bool) -> str:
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
               d.source_type,
               d.source_key,
               d.serving_version AS source_version,
               c.chunk_index,
               d.title AS doc_title,
               c.section_title,
               c.content,
               c.content_hash,
               d.metadata,
               r.rrf_score,
               NULL::bigint AS dense_rank,
               r.fts_rank,
               r.bigm_rank
        FROM rrf r
        JOIN knowledge.rag_chunks AS c ON c.id = r.id
        JOIN knowledge.source_documents AS d ON d.id = c.source_document_id
        ORDER BY r.rrf_score DESC, c.id ASC
        LIMIT %(candidate_limit)s
    """.replace("__FTS_CTE__", fts_cte).replace("__BIGM_CTE__", bigm_cte)


async def fetch_vector_candidates(
    pool: AsyncConnectionPool[Any],
    *,
    query_vec: HalfVector,
    fetch_limit: int,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> list[dict[str, Any]]:
    timeout_sql = _statement_timeout_sql(statement_timeout_ms)
    async with pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(timeout_sql)
        await cur.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
        await cur.execute(
            """
            WITH vec_raw AS MATERIALIZED (
                SELECT c.id,
                       c.source_document_id,
                       c.chunk_index,
                       c.section_title,
                       c.content,
                       c.content_hash,
                       (1.0 - (c.embedding <=> %(query_vec)s::extensions.halfvec)) AS cosine_sim
                FROM knowledge.rag_chunks AS c
                ORDER BY c.embedding <=> %(query_vec)s::extensions.halfvec ASC
                LIMIT %(limit)s
            )
            SELECT v.id,
                   d.source_type,
                   d.source_key,
                   d.serving_version AS source_version,
                   v.chunk_index,
                   d.title AS doc_title,
                   v.section_title,
                   v.content,
                   v.content_hash,
                   d.metadata,
                   v.cosine_sim
            FROM vec_raw AS v
            JOIN knowledge.source_documents AS d ON d.id = v.source_document_id
            WHERE v.cosine_sim <> 'NaN'::float8
            ORDER BY v.cosine_sim DESC, v.id ASC
            """,
            {"query_vec": query_vec, "limit": fetch_limit},
        )
        return list(await cur.fetchall())


async def fetch_lexical_rrf_candidates(
    pool: AsyncConnectionPool[Any],
    *,
    tsquery: str,
    bigm_patterns: list[str],
    channel_limit: int,
    rrf_k: int,
    candidate_limit: int,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> list[dict[str, Any]]:
    sql = build_lexical_rrf_sql(has_fts=bool(tsquery), has_bigm=bool(bigm_patterns))
    params: dict[str, Any] = {
        "tsquery": tsquery,
        "bigm_patterns": bigm_patterns,
        "channel_limit": channel_limit,
        "rrf_k": rrf_k,
        "candidate_limit": candidate_limit,
    }
    timeout_sql = _statement_timeout_sql(statement_timeout_ms)
    async with pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(timeout_sql)
        await cur.execute(sql, params)
        return list(await cur.fetchall())


async def fetch_hybrid_rrf_candidates(
    pool: AsyncConnectionPool[Any],
    *,
    query_vec: HalfVector,
    tsquery: str,
    bigm_patterns: list[str],
    channel_limit: int,
    rrf_k: int,
    candidate_limit: int,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> list[dict[str, Any]]:
    sql = build_hybrid_rrf_sql(has_fts=bool(tsquery), has_bigm=bool(bigm_patterns))
    params: dict[str, Any] = {
        "query_vec": query_vec,
        "tsquery": tsquery,
        "bigm_patterns": bigm_patterns,
        "channel_limit": channel_limit,
        "rrf_k": rrf_k,
        "candidate_limit": candidate_limit,
    }
    timeout_sql = _statement_timeout_sql(statement_timeout_ms)
    async with pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(timeout_sql)
        await cur.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
        await cur.execute(sql, params)
        return list(await cur.fetchall())
