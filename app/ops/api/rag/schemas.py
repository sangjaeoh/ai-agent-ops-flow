from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.shared.contracts.retrieval import ServingSyncCounts, SourceSyncStateSummary, WorkerSyncCounts


class RagSyncStatusResponse(BaseModel):
    outbox_pending: int
    outbox_publishing: int
    outbox_dead_letter: int
    knowledge_status: Literal["ok", "unavailable"]
    worker_counts: WorkerSyncCounts | None = None
    serving_counts: ServingSyncCounts | None = None
    recent_states: list[SourceSyncStateSummary] = Field(default_factory=list)
