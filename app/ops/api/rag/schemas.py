from __future__ import annotations

from typing import Literal

from app.shared.contracts.retrieval import ServingSyncCounts, SourceSyncStateSummary, WorkerSyncCounts
from app.shared.http.schemas import PageResponse


class RagSyncStatusResponse(PageResponse[SourceSyncStateSummary]):
    outbox_pending: int
    outbox_publishing: int
    outbox_dead_letter: int
    knowledge_status: Literal["ok", "unavailable"]
    worker_counts: WorkerSyncCounts | None = None
    serving_counts: ServingSyncCounts | None = None
