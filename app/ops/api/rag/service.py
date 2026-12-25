from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.infra.retrieval_client import RetrievalClient, RetrievalServiceUnavailableError
from app.ops.api.rag.repository import get_ops_outbox_summary
from app.ops.api.rag.schemas import RagSyncStatusResponse

logger = logging.getLogger(__name__)


def _build_unavailable_sync_status(outbox_summary: dict[str, int]) -> RagSyncStatusResponse:
    return RagSyncStatusResponse(
        outbox_pending=outbox_summary["outbox_pending"],
        outbox_publishing=outbox_summary["outbox_publishing"],
        outbox_dead_letter=outbox_summary["outbox_dead_letter"],
        knowledge_status="unavailable",
        worker_counts=None,
        serving_counts=None,
        recent_states=[],
    )


async def get_rag_sync_status(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    retrieval_client: RetrievalClient | None,
    limit: int = 20,
) -> RagSyncStatusResponse:
    # 외부 retrieval-service HTTP I/O 대기 전에 ops DB 커넥션을 먼저 반환한다.
    async with session_factory() as session:
        outbox_summary = await get_ops_outbox_summary(session)

    if retrieval_client is None:
        return _build_unavailable_sync_status(outbox_summary)

    try:
        knowledge = await retrieval_client.get_sync_status(limit=limit)
    except RetrievalServiceUnavailableError as exc:
        logger.warning(
            "BFF 동기화 상태 조회 중 retrieval-service 연결 불가: %s",
            exc,
            extra={"event": "bff_sync_status_knowledge_unavailable"},
        )
        return _build_unavailable_sync_status(outbox_summary)

    return RagSyncStatusResponse(
        outbox_pending=outbox_summary["outbox_pending"],
        outbox_publishing=outbox_summary["outbox_publishing"],
        outbox_dead_letter=outbox_summary["outbox_dead_letter"],
        knowledge_status="ok",
        worker_counts=knowledge.worker_counts,
        serving_counts=knowledge.serving_counts,
        recent_states=knowledge.recent_states,
    )
