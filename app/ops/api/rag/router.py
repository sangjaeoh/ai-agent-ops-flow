from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from app.ops.api.core.dependencies import OpsRuntimeDep, OpsSessionFactoryDep
from app.ops.api.rag.schemas import RagSyncStatusResponse
from app.ops.api.rag.service import get_rag_sync_status

router = APIRouter(prefix="/api/v1/rag", tags=["rag"])


@router.get("/sync-status", response_model=RagSyncStatusResponse)
async def rag_sync_status(
    runtime: OpsRuntimeDep,
    session_factory: OpsSessionFactoryDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RagSyncStatusResponse:
    return await get_rag_sync_status(
        session_factory=session_factory,
        retrieval_client=runtime.retrieval_client,
        limit=limit,
    )
