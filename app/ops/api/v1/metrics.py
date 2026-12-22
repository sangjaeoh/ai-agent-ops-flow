from __future__ import annotations

from fastapi import APIRouter, Response

from app.ops.dependencies import OpsRuntimeDep

router = APIRouter(tags=["observability"])


@router.get("/metrics", include_in_schema=False)
async def get_metrics(runtime: OpsRuntimeDep) -> Response:
    payload, media_type = runtime.metrics.render()
    return Response(content=payload, media_type=media_type)
