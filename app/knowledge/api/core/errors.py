from __future__ import annotations

import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from app.knowledge.common.ml_client import MLServiceUnavailableError
from app.shared.http.errors import register_common_error_handlers

logger = logging.getLogger(__name__)

__all__ = ["register_error_handlers"]


def register_error_handlers(app: FastAPI) -> None:
    register_common_error_handlers(app)

    @app.exception_handler(MLServiceUnavailableError)
    async def handle_ml_unavailable(_request: Request, exc: MLServiceUnavailableError) -> JSONResponse:
        logger.warning("검색 처리 중 ML 서비스 이용 불가: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "ml_service_unavailable", "detail": str(exc)},
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(PoolTimeout)
    async def handle_pool_timeout(_request: Request, _exc: PoolTimeout) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "db_pool_exhausted", "detail": "Knowledge DB connection pool is saturated."},
            headers={"Retry-After": "5"},
        )
