from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pgvector import HalfVector
from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import Integer, Select, Text, any_, bindparam, cast, func, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.common.models import RagChunk, SourceDocument

DEFAULT_DB_STATEMENT_TIMEOUT_MS = 3000

_SET_SEARCH_READ_ISOLATION_SQL = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
_SET_TIMEOUT_ONLY_STMT = select(func.set_config("statement_timeout", bindparam("timeout_ms"), True))
_SET_TIMEOUT_AND_HNSW_STMT = select(
    func.set_config("statement_timeout", bindparam("timeout_ms"), True),
    func.set_config("hnsw.iterative_scan", "relaxed_order", True),
)


@dataclass(frozen=True, slots=True)
class DenseCandidate:
    chunk_id: UUID
    cosine_sim: float


@dataclass(frozen=True, slots=True)
class FtsCandidate:
    chunk_id: UUID
    fts_rank: float


def _as_uuid(raw_id: Any) -> UUID:
    return raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))


def build_dense_candidates_stmt() -> Select[Any]:
    # WHY: knowledge_rw Role은 search_path = knowledge, extensions를 유지하므로 HALFVEC(1024)가 extensions.halfvec로 해석된다.
    query_vec_param = cast(bindparam("query_vec", type_=HALFVEC(1024)), HALFVEC(1024))
    cosine_dist = RagChunk.embedding.cosine_distance(query_vec_param)
    return (
        select(
            RagChunk.id,
            (literal(1.0) - cosine_dist).label("cosine_sim"),
        )
        .order_by(cosine_dist.asc())
        .limit(bindparam("limit", type_=Integer))
    )


def build_fts_candidates_stmt() -> Select[Any]:
    tsq = func.to_tsquery("simple", bindparam("tsquery", type_=Text))
    fts_rank = func.ts_rank_cd(RagChunk.tsv_content, tsq).label("fts_rank")
    return (
        select(
            RagChunk.id,
            fts_rank,
        )
        .where(RagChunk.tsv_content.bool_op("@@")(tsq))
        .order_by(fts_rank.desc(), RagChunk.id.asc())
        .limit(bindparam("limit", type_=Integer))
    )


def build_chunks_by_ids_stmt() -> Select[Any]:
    # WHY: raw_body TOAST 읽기를 차단하기 위해 명시 컬럼만 조회하고, = ANY(:chunk_ids::uuid[])로 가변 IN 캐시 오염을 막는다.
    chunk_ids_param = bindparam("chunk_ids", type_=ARRAY(PG_UUID(as_uuid=True)))
    return (
        select(
            RagChunk.id,
            SourceDocument.source_type,
            SourceDocument.source_key,
            SourceDocument.serving_version.label("source_version"),
            RagChunk.chunk_index,
            SourceDocument.title.label("doc_title"),
            RagChunk.section_title,
            RagChunk.content,
            RagChunk.content_hash,
            SourceDocument.metadata_.label("metadata"),
        )
        .join(SourceDocument, SourceDocument.id == RagChunk.source_document_id)
        .where(RagChunk.id == any_(chunk_ids_param))
    )


_DENSE_CANDIDATES_STMT = build_dense_candidates_stmt()
_FTS_CANDIDATES_STMT = build_fts_candidates_stmt()
_CHUNKS_BY_IDS_STMT = build_chunks_by_ids_stmt()


async def configure_search_read_transaction(
    session: AsyncSession,
    *,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
    enable_hnsw_iterative_scan: bool = False,
) -> None:
    timeout_ms = max(1, int(statement_timeout_ms))
    await session.execute(_SET_SEARCH_READ_ISOLATION_SQL)
    config_stmt = _SET_TIMEOUT_AND_HNSW_STMT if enable_hnsw_iterative_scan else _SET_TIMEOUT_ONLY_STMT
    await session.execute(config_stmt, {"timeout_ms": f"{timeout_ms}ms"})


async def fetch_dense_candidates(
    session: AsyncSession,
    *,
    query_vec: HalfVector,
    limit: int,
) -> list[DenseCandidate]:
    if limit <= 0:
        return []
    rows = (
        await session.execute(
            _DENSE_CANDIDATES_STMT,
            {"query_vec": query_vec, "limit": limit},
        )
    ).all()
    candidates = [
        DenseCandidate(chunk_id=_as_uuid(row.id), cosine_sim=sim)
        for row in rows
        if math.isfinite(sim := float(row.cosine_sim))
    ]
    candidates.sort(key=lambda item: (-item.cosine_sim, item.chunk_id))
    return candidates


async def fetch_fts_candidates(
    session: AsyncSession,
    *,
    tsquery: str,
    limit: int,
) -> list[FtsCandidate]:
    if not tsquery or limit <= 0:
        return []
    rows = (
        await session.execute(
            _FTS_CANDIDATES_STMT,
            {"tsquery": tsquery, "limit": limit},
        )
    ).all()
    return [FtsCandidate(chunk_id=_as_uuid(row.id), fts_rank=float(row.fts_rank)) for row in rows]


async def fetch_chunks_by_ids(
    session: AsyncSession,
    *,
    chunk_ids: Sequence[UUID],
) -> dict[UUID, dict[str, Any]]:
    if not chunk_ids:
        return {}
    rows = (
        (
            await session.execute(
                _CHUNKS_BY_IDS_STMT,
                {"chunk_ids": list(chunk_ids)},
            )
        )
        .mappings()
        .all()
    )
    return {_as_uuid(row["id"]): dict(row) for row in rows}
