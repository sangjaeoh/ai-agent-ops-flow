from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.knowledge.api.core.auth import require_internal_token
from app.knowledge.api.core.dependencies import KnowledgeSessionFactoryDep, RetrievalRuntimeDep
from app.knowledge.api.sync.service import get_knowledge_sync_status
from app.shared.contracts.retrieval import KnowledgeSyncStatusResponse, SyncStatusRequest

router = APIRouter(prefix="/v1", tags=["sync"])


@router.get(
    "/sync-status",
    response_model=KnowledgeSyncStatusResponse,
    dependencies=[Depends(require_internal_token)],
)
async def sync_status(
    params: Annotated[SyncStatusRequest, Query()],
    session_factory: KnowledgeSessionFactoryDep,
    runtime: RetrievalRuntimeDep,
) -> KnowledgeSyncStatusResponse:
    return await get_knowledge_sync_status(
        session_factory,
        status_filter=params.status,
        page=params.page,
        size=params.size,
        statement_timeout_ms=runtime.settings.db_statement_timeout_ms,
    )
