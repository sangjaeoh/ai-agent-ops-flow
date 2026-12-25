from __future__ import annotations

import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.knowledge.common.ml_client import MLServiceUnavailableError
from app.shared.http.errors import register_common_error_handlers

logger = logging.getLogger(__name__)


class EvalSearchModeDisabledError(Exception):
    """평가용 검색 모드가 비활성화된 상태에서 비표준 검색 모드를 요청할 때 발생한다."""


__all__ = ["EvalSearchModeDisabledError", "register_error_handlers"]


def register_error_handlers(app: FastAPI) -> None:
    register_common_error_handlers(app)

    @app.exception_handler(EvalSearchModeDisabledError)
    async def handle_eval_search_mode_disabled(_request: Request, exc: EvalSearchModeDisabledError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"code": "forbidden", "detail": str(exc)},
        )

    @app.exception_handler(MLServiceUnavailableError)
    async def handle_ml_unavailable(_request: Request, exc: MLServiceUnavailableError) -> JSONResponse:
        logger.warning(
            "검색 처리 중 ML 서비스 이용 불가: %s",
            exc,
            extra={"event": "ml_service_unavailable"},
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "ml_service_unavailable", "detail": str(exc)},
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(SQLAlchemyTimeoutError)
    async def handle_pool_timeout(_request: Request, _exc: SQLAlchemyTimeoutError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "db_pool_exhausted", "detail": "Knowledge DB connection pool is saturated."},
            headers={"Retry-After": "5"},
        )
