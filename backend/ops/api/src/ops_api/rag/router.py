from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from ops_api.core.dependencies import OpsRuntimeDep, OpsSessionFactoryDep
from ops_api.rag.schemas import RagSyncStatusResponse
from ops_api.rag.service import get_rag_sync_status
from shared.contracts.retrieval import SyncStatusRequest

router = APIRouter(prefix="/api/v1/rag", tags=["rag"])


@router.get("/sync-status", response_model=RagSyncStatusResponse)
async def rag_sync_status(
    params: Annotated[SyncStatusRequest, Query()],
    runtime: OpsRuntimeDep,
    session_factory: OpsSessionFactoryDep,
) -> RagSyncStatusResponse:
    return await get_rag_sync_status(
        session_factory=session_factory,
        retrieval_client=runtime.retrieval_client,
        status_filter=params.status,
        page=params.page,
        size=params.size,
    )
