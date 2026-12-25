from __future__ import annotations

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.ops.api.core.cursor import InvalidCursorError
from app.ops.api.infra.locks import ThreadLockUnavailableError
from app.shared.contracts.events import EventPayloadTooLargeError
from app.shared.http.errors import build_problem_response, register_common_error_handlers
from app.shared.http.middleware import DEFAULT_CSP_POLICY


class RepositoryNotFoundError(Exception):
    """대상 엔티티가 없거나 이미 삭제된 상태일 때 발생한다."""


class OptimisticLockConflictError(Exception):
    """낙관적 버전 잠금 또는 개정판 고유 제약이 충돌할 때 발생한다."""


class InvalidDepartmentError(Exception):
    """존재하지 않거나 비활성화된 부서 코드가 전달되었을 때 발생한다."""


DB_POOL_TIMEOUT_ERRORS: tuple[type[Exception], ...] = (PoolTimeout, SQLAlchemyTimeoutError)

__all__ = [
    "DB_POOL_TIMEOUT_ERRORS",
    "InvalidCursorError",
    "InvalidDepartmentError",
    "OptimisticLockConflictError",
    "RepositoryNotFoundError",
    "register_error_handlers",
]


def register_error_handlers(app: FastAPI) -> None:
    register_common_error_handlers(app, csp_policy=DEFAULT_CSP_POLICY, vary_header="X-User-Id")

    @app.exception_handler(InvalidCursorError)
    async def handle_invalid_cursor(request: Request, exc: InvalidCursorError) -> JSONResponse:
        return build_problem_response(
            request,
            status_code=status.HTTP_400_BAD_REQUEST,
            code="invalid_cursor",
            detail=str(exc) or "Pagination cursor is invalid.",
        )

    @app.exception_handler(EventPayloadTooLargeError)
    async def handle_payload_too_large(request: Request, exc: EventPayloadTooLargeError) -> JSONResponse:
        return build_problem_response(
            request,
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            code="payload_too_large",
            detail=str(exc),
        )

    @app.exception_handler(RepositoryNotFoundError)
    async def handle_not_found(request: Request, exc: RepositoryNotFoundError) -> JSONResponse:
        return build_problem_response(
            request,
            status_code=status.HTTP_404_NOT_FOUND,
            code="not_found",
            detail=str(exc),
        )

    @app.exception_handler(OptimisticLockConflictError)
    async def handle_version_conflict(request: Request, exc: OptimisticLockConflictError) -> JSONResponse:
        return build_problem_response(
            request,
            status_code=status.HTTP_409_CONFLICT,
            code="version_conflict",
            detail=str(exc),
        )

    @app.exception_handler(InvalidDepartmentError)
    async def handle_invalid_department(request: Request, exc: InvalidDepartmentError) -> JSONResponse:
        return build_problem_response(
            request,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="invalid_department",
            detail=str(exc),
        )

    @app.exception_handler(ThreadLockUnavailableError)
    async def handle_lock_unavailable(request: Request, exc: ThreadLockUnavailableError) -> JSONResponse:
        runtime = getattr(request.app.state, "runtime", None)
        metrics = getattr(runtime, "metrics", None)
        if metrics is not None:
            metrics.lock_backend_unavailable_total.inc()
        return build_problem_response(
            request,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="lock_backend_unavailable",
            detail=str(exc) or "Thread lock backend is temporarily unavailable.",
            headers={"Retry-After": "5"},
        )

    async def _handle_db_pool_timeout(request: Request, _exc: Exception) -> JSONResponse:
        runtime = getattr(request.app.state, "runtime", None)
        metrics = getattr(runtime, "metrics", None)
        if metrics is not None:
            metrics.db_pool_exhausted_total.inc()
        return build_problem_response(
            request,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="db_pool_exhausted",
            detail="Database connection pool is saturated. Please retry shortly.",
            headers={"Retry-After": "5"},
        )

    for timeout_exc_type in DB_POOL_TIMEOUT_ERRORS:
        app.add_exception_handler(timeout_exc_type, _handle_db_pool_timeout)
