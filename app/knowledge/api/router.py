from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse

from app.knowledge.api.runtime import RetrievalRuntimeDep, require_internal_token
from app.knowledge.api.schemas import RetrievalHealthResponse, RetrievalReadyResponse
from app.knowledge.api.sync_status import get_knowledge_sync_status
from app.shared.contracts.enums import SearchMode
from app.shared.contracts.retrieval import (
    KnowledgeSyncStatusResponse,
    SearchItem,
    SearchRequest,
    SearchResponse,
)
from app.shared.db.pool import check_db_health
from app.shared.http.errors import ApiError

router = APIRouter()


@router.post(
    "/v1/search",
    response_model=SearchResponse,
    dependencies=[Depends(require_internal_token)],
    tags=["search"],
)
async def search_knowledge(
    payload: SearchRequest,
    runtime: RetrievalRuntimeDep,
) -> SearchResponse:
    if not runtime.settings.allow_eval_search_mode and payload.mode != SearchMode.HYBRID_RERANK:
        raise ApiError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="forbidden",
            detail=(
                f"Search mode '{payload.mode}' is disabled when ALLOW_EVAL_SEARCH_MODE=false. Use 'hybrid_rerank'."
            ),
        )

    retriever_instance = runtime.require_retriever()
    result = await retriever_instance.search(payload.query, top_k=payload.top_k, mode=payload.mode)
    return SearchResponse(
        query=result.query,
        mode=result.mode,
        abstained=result.abstained,
        signal=result.signal,
        items=[SearchItem.model_validate(item) for item in result.items],
    )


@router.get(
    "/v1/sync-status",
    response_model=KnowledgeSyncStatusResponse,
    dependencies=[Depends(require_internal_token)],
    tags=["sync"],
)
async def sync_status(
    runtime: RetrievalRuntimeDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> KnowledgeSyncStatusResponse:
    pool = runtime.require_knowledge_pool()
    return await get_knowledge_sync_status(pool, limit=limit)


@router.get("/health", response_model=RetrievalHealthResponse, tags=["system"])
async def health(runtime: RetrievalRuntimeDep) -> RetrievalHealthResponse:
    return RetrievalHealthResponse(status="ok", service=runtime.settings.service_name)


@router.get("/ready", response_model=RetrievalReadyResponse, tags=["system"])
async def ready(runtime: RetrievalRuntimeDep) -> RetrievalReadyResponse | JSONResponse:
    db_ok = await check_db_health(runtime.knowledge_pool)
    if not db_ok:
        payload = RetrievalReadyResponse(status="not_ready", knowledge_db="error")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload.model_dump(),
            headers={"Retry-After": "5"},
        )
    return RetrievalReadyResponse(status="ready", knowledge_db="ok")
