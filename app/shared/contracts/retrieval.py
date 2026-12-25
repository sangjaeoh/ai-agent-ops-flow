from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.shared.contracts.enums import (
    RetrievalSignal,
    SearchMode,
    ServingStatus,
    SourceType,
    SyncErrorCode,
    SyncStatus,
)


class SearchRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    query: str = Field(max_length=4000)
    top_k: int = Field(default=5, ge=1, le=50)
    mode: SearchMode = SearchMode.HYBRID_RERANK


class SearchItem(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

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
    rrf_score: float
    channel_ranks: dict[str, int] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    query: str
    mode: SearchMode
    abstained: bool
    signal: RetrievalSignal
    items: list[SearchItem] = Field(default_factory=list)


class WorkerSyncCounts(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    synced: int = 0
    failed: int = 0
    dead_letter: int = 0


class ServingSyncCounts(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    active: int = 0
    deleted: int = 0
    none: int = 0


class SourceSyncStateSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    source_type: str
    source_key: str
    title: str | None = None
    serving_status: ServingStatus
    serving_version: int
    serving_op_rank: int
    last_attempt_version: int
    last_attempt_op_rank: int
    last_attempt_status: SyncStatus
    last_error_code: SyncErrorCode | None = None
    retry_count: int = 0
    updated_at: datetime


class KnowledgeSyncStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    worker_counts: WorkerSyncCounts
    serving_counts: ServingSyncCounts
    recent_states: list[SourceSyncStateSummary] = Field(default_factory=list)
