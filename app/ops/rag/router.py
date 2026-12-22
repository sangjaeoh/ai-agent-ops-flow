from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Query

from app.ops.core.dependencies import OpsRuntimeDep, OpsSessionFactoryDep
from app.ops.core.outbox import get_ops_outbox_summary
from app.ops.infra.retrieval_client import RetrievalServiceUnavailableError
from app.ops.rag.schemas import RagSyncStatusResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/rag", tags=["rag"])


@router.get("/sync-status", response_model=RagSyncStatusResponse)
async def rag_sync_status(
    runtime: OpsRuntimeDep,
    session_factory: OpsSessionFactoryDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RagSyncStatusResponse:
    """Ops 아웃박스 집계와 내부 retrieval-service 동기화 상태를 합쳐 반환하는 BFF 엔드포인트."""
    # 외부 retrieval-service HTTP I/O 대기 전에 ops DB 커넥션을 먼저 반환한다.
    async with session_factory() as session:
        outbox_summary = await get_ops_outbox_summary(session)

    retrieval_client = runtime.retrieval_client
    if retrieval_client is None:
        return RagSyncStatusResponse(
            outbox_pending=outbox_summary["outbox_pending"],
            outbox_publishing=outbox_summary["outbox_publishing"],
            outbox_dead_letter=outbox_summary["outbox_dead_letter"],
            knowledge_status="unavailable",
            worker_counts=None,
            recent_states=[],
        )

    try:
        knowledge = await retrieval_client.get_sync_status(limit=limit)
    except RetrievalServiceUnavailableError as exc:
        logger.warning(
            "BFF 동기화 상태 조회 중 retrieval-service 연결 불가: %s",
            exc,
            extra={"event": "bff_sync_status_knowledge_unavailable"},
        )
        return RagSyncStatusResponse(
            outbox_pending=outbox_summary["outbox_pending"],
            outbox_publishing=outbox_summary["outbox_publishing"],
            outbox_dead_letter=outbox_summary["outbox_dead_letter"],
            knowledge_status="unavailable",
            worker_counts=None,
            recent_states=[],
        )

    return RagSyncStatusResponse(
        outbox_pending=outbox_summary["outbox_pending"],
        outbox_publishing=outbox_summary["outbox_publishing"],
        outbox_dead_letter=outbox_summary["outbox_dead_letter"],
        knowledge_status="ok",
        worker_counts=knowledge.worker_counts,
        recent_states=knowledge.recent_states,
    )
