from __future__ import annotations

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse

from app.knowledge.api.core.dependencies import RetrievalRuntimeDep
from app.knowledge.api.system.schemas import RetrievalHealthResponse, RetrievalReadyResponse
from app.shared.db.pool import check_db_health

router = APIRouter()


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
