from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.infra.retrieval_client import RetrievalClient, RetrievalServiceUnavailableError
from app.ops.api.rag.repository import get_ops_outbox_summary
from app.ops.api.rag.schemas import RagSyncStatusResponse
from app.shared.contracts.retrieval import SyncStatusFilter
from app.shared.http.schemas import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)


def _build_unavailable_sync_status(
    outbox_summary: dict[str, int],
    *,
    page: int,
    size: int,
) -> RagSyncStatusResponse:
    return RagSyncStatusResponse(
        outbox_pending=outbox_summary["outbox_pending"],
        outbox_publishing=outbox_summary["outbox_publishing"],
        outbox_dead_letter=outbox_summary["outbox_dead_letter"],
        knowledge_status="unavailable",
        worker_counts=None,
        serving_counts=None,
        items=[],
        page=page,
        size=size,
        total_items=0,
        total_pages=0,
        has_next=False,
        has_prev=False,
    )


async def get_rag_sync_status(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    retrieval_client: RetrievalClient | None,
    status_filter: SyncStatusFilter = "all",
    page: int = 1,
    size: int = DEFAULT_PAGE_SIZE,
) -> RagSyncStatusResponse:
    # 외부 retrieval-service HTTP I/O 대기 전에 ops DB 커넥션을 먼저 반환한다.
    async with session_factory() as session:
        outbox_summary = await get_ops_outbox_summary(session)

    if retrieval_client is None:
        return _build_unavailable_sync_status(outbox_summary, page=page, size=size)

    try:
        knowledge = await retrieval_client.get_sync_status(
            status_filter=status_filter,
            page=page,
            size=size,
        )
    except RetrievalServiceUnavailableError as exc:
        logger.warning(
            "BFF 동기화 상태 조회 중 retrieval-service 연결 불가: %s",
            exc,
            extra={"event": "bff_sync_status_knowledge_unavailable"},
        )
        return _build_unavailable_sync_status(outbox_summary, page=page, size=size)

    return RagSyncStatusResponse(
        outbox_pending=outbox_summary["outbox_pending"],
        outbox_publishing=outbox_summary["outbox_publishing"],
        outbox_dead_letter=outbox_summary["outbox_dead_letter"],
        knowledge_status="ok",
        worker_counts=knowledge.worker_counts,
        serving_counts=knowledge.serving_counts,
        items=knowledge.items,
        page=knowledge.page,
        size=knowledge.size,
        total_items=knowledge.total_items,
        total_pages=knowledge.total_pages,
        has_next=knowledge.has_next,
        has_prev=knowledge.has_prev,
    )
