from __future__ import annotations

from fastapi import APIRouter, Response, status
from fastapi.responses import JSONResponse

from app.ops.api.core.dependencies import OpsRuntimeDep
from app.ops.api.system.schemas import HealthResponse, ReadyResponse
from app.shared.db.sqlalchemy import check_engine_health

router = APIRouter()


@router.get("/health", response_model=HealthResponse, tags=["system"])
async def health(ops_runtime: OpsRuntimeDep) -> HealthResponse:
    return HealthResponse(status="ok", service=ops_runtime.settings.service_name)


@router.get("/ready", response_model=ReadyResponse, tags=["system"])
async def ready(ops_runtime: OpsRuntimeDep) -> ReadyResponse | JSONResponse:
    draining = ops_runtime.is_draining
    ops_db_ok, _ = await check_engine_health(ops_runtime.ops_engine, timeout_sec=3.0)

    if draining or not ops_db_ok:
        payload = ReadyResponse(
            status="not_ready",
            ops_db="ok" if ops_db_ok else "error",
            draining=draining,
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload.model_dump(),
            headers={"Retry-After": "5"},
        )
    return ReadyResponse(
        status="ready",
        ops_db="ok",
        draining=False,
    )


@router.get("/metrics", include_in_schema=False, tags=["observability"])
async def get_metrics(runtime: OpsRuntimeDep) -> Response:
    payload, media_type = runtime.metrics.render()
    return Response(content=payload, media_type=media_type)
