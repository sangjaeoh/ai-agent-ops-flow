from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.shared.contracts.enums import RetrievalSignal, SearchMode, SourceType, SyncErrorCode, SyncStatus


class SearchRequest(BaseModel):
    """`retrieval-service` `/v1/search` 표준 요청 DTO."""

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    query: str = Field(max_length=4000)
    top_k: int = Field(default=5, ge=1, le=50)
    mode: SearchMode = SearchMode.HYBRID_RERANK


class SearchItem(BaseModel):
    """`retrieval-service` 검색 결과 청크 1건의 정본 DTO."""

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    source_id: str
    doc_key: str
    source_type: SourceType
    source_key: str
    source_record_id: int
    source_version: int
    chunk_index: int
    title: str
    section_title: str
    content: str
    score: float
    rrf_score: float
    channel_ranks: dict[str, int] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    """`retrieval-service` `/v1/search` 정본 응답 DTO."""

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    query: str
    mode: SearchMode
    abstained: bool
    signal: RetrievalSignal
    items: list[SearchItem] = Field(default_factory=list)


class WorkerSyncCounts(BaseModel):
    """`knowledge.source_sync_state` 상태별 집계 건수."""

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    synced: int = 0
    failed: int = 0
    dead_letter: int = 0


class SourceSyncStateSummary(BaseModel):
    """최근 갱신된 문서별 Knowledge 동기화 상태 요약."""

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    source_type: str
    source_key: str
    last_source_version: int
    last_op_rank: int
    last_status: SyncStatus
    last_error_code: SyncErrorCode | None = None
    retry_count: int = 0
    updated_at: datetime


class KnowledgeSyncStatusResponse(BaseModel):
    """`retrieval-service` `/v1/sync-status` 정본 응답 DTO."""

    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    worker_counts: WorkerSyncCounts
    recent_states: list[SourceSyncStateSummary] = Field(default_factory=list)
