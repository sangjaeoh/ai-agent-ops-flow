from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.knowledge.api.core.auth import require_internal_token
from app.knowledge.api.core.dependencies import KnowledgeSessionFactoryDep, RetrievalRuntimeDep
from app.knowledge.api.sync.service import get_knowledge_sync_status
from app.shared.contracts.retrieval import KnowledgeSyncStatusResponse

router = APIRouter(prefix="/v1", tags=["sync"])


@router.get(
    "/sync-status",
    response_model=KnowledgeSyncStatusResponse,
    dependencies=[Depends(require_internal_token)],
)
async def sync_status(
    session_factory: KnowledgeSessionFactoryDep,
    runtime: RetrievalRuntimeDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> KnowledgeSyncStatusResponse:
    return await get_knowledge_sync_status(
        session_factory,
        limit=limit,
        statement_timeout_ms=runtime.settings.db_statement_timeout_ms,
    )
