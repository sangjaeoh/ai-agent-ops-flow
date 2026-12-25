from __future__ import annotations

from fastapi import APIRouter, Depends

from knowledge_api.core.auth import require_internal_token
from knowledge_api.core.dependencies import RetrievalRuntimeDep
from knowledge_api.search.service import execute_search
from shared.contracts.retrieval import SearchRequest, SearchResponse

router = APIRouter(prefix="/v1", tags=["search"])


@router.post(
    "/search",
    response_model=SearchResponse,
    dependencies=[Depends(require_internal_token)],
)
async def search_knowledge(
    payload: SearchRequest,
    runtime: RetrievalRuntimeDep,
) -> SearchResponse:
    return await execute_search(
        payload,
        allow_eval_search_mode=runtime.settings.allow_eval_search_mode,
        resolve_retriever=runtime.require_retriever,
    )
