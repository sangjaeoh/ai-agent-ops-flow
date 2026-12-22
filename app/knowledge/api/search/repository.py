from __future__ import annotations

from typing import Any

from pgvector import Vector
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


async def fetch_vector_candidates(
    pool: AsyncConnectionPool[Any],
    *,
    query_vec: Vector,
    fetch_limit: int,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> list[dict[str, Any]]:
    timeout_sql = _statement_timeout_sql(statement_timeout_ms)
    async with pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(timeout_sql)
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
    query_vec: Vector,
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
