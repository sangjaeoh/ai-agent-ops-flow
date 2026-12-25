from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from shared.http.middleware import (
    DEFAULT_CSP_POLICY,
    build_fallback_error_headers,
    resolve_trace_id,
)
from shared.http.schemas import (
    PROBLEM_JSON_MEDIA_TYPE,
    ProblemDetailResponse,
    ValidationErrorItem,
)
from shared.runtime.logging import trace_id_var

logger = logging.getLogger(__name__)

_STATUS_CODE_MAP: dict[int, str] = {
    status.HTTP_400_BAD_REQUEST: "bad_request",
    status.HTTP_401_UNAUTHORIZED: "unauthorized",
    status.HTTP_403_FORBIDDEN: "forbidden",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
    status.HTTP_409_CONFLICT: "conflict",
    status.HTTP_413_CONTENT_TOO_LARGE: "payload_too_large",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "validation_error",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "internal_error",
    status.HTTP_503_SERVICE_UNAVAILABLE: "service_unavailable",
}

_STATUS_TITLE_MAP: dict[int, str] = {
    status.HTTP_400_BAD_REQUEST: "Bad Request",
    status.HTTP_401_UNAUTHORIZED: "Unauthorized",
    status.HTTP_403_FORBIDDEN: "Forbidden",
    status.HTTP_404_NOT_FOUND: "Not Found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "Method Not Allowed",
    status.HTTP_409_CONFLICT: "Conflict",
    status.HTTP_413_CONTENT_TOO_LARGE: "Content Too Large",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "Validation Failed",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "Internal Server Error",
    status.HTTP_503_SERVICE_UNAVAILABLE: "Service Unavailable",
}

_VALUE_ERROR_PREFIX = "Value error, "


class ApiError(Exception):
    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.headers = headers
        super().__init__(detail)


def resolve_request_trace_id(request: Request) -> str:
    ctx_trace = (trace_id_var.get() or "").strip()
    if ctx_trace:
        return ctx_trace
    state_trace = str(getattr(request.state, "trace_id", "") or "").strip()
    if state_trace:
        return state_trace
    return resolve_trace_id(request.headers.get("x-trace-id"))


def _clean_validation_message(raw_msg: str) -> str:
    if raw_msg.startswith(_VALUE_ERROR_PREFIX):
        return raw_msg[len(_VALUE_ERROR_PREFIX) :]
    return raw_msg


def parse_validation_error_items(errors: Any) -> list[ValidationErrorItem]:
    if not isinstance(errors, list):
        return [ValidationErrorItem(field="", reason="validation_error", message=str(errors))]
    items: list[ValidationErrorItem] = []
    for item in errors:
        if isinstance(item, dict):
            loc_items = item.get("loc") or ()
            field = ".".join(str(part) for part in loc_items)
            reason = str(item.get("type") or "validation_error")
            message = _clean_validation_message(str(item.get("msg", "Invalid value")))
            items.append(ValidationErrorItem(field=field, reason=reason, message=message))
        else:
            items.append(ValidationErrorItem(field="", reason="validation_error", message=str(item)))
    return items


def format_validation_errors(errors: Any) -> str:
    items = parse_validation_error_items(errors)
    messages = [f"{item.field}: {item.message}" if item.field else item.message for item in items]
    return "; ".join(messages) if messages else "Request validation failed."


def _is_json_decode_error(errors: Any) -> bool:
    if not isinstance(errors, list):
        return False
    return any(isinstance(item, dict) and item.get("type") == "json_invalid" for item in errors)


def build_problem_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    detail: str,
    headers: Mapping[str, str] | None = None,
    errors: list[ValidationErrorItem] | None = None,
    trace_id: str | None = None,
) -> JSONResponse:
    resolved_trace_id = trace_id or resolve_request_trace_id(request)
    payload = ProblemDetailResponse(
        type=f"urn:ops-flow:error:{code}",
        title=_STATUS_TITLE_MAP.get(status_code, "Error"),
        status=status_code,
        code=code,
        detail=detail,
        instance=request.url.path,
        trace_id=resolved_trace_id,
        errors=errors if errors else None,
    )
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(exclude_none=True),
        headers=dict(headers) if headers else None,
        media_type=PROBLEM_JSON_MEDIA_TYPE,
    )


def register_common_error_handlers(
    app: FastAPI,
    *,
    csp_policy: str | None = DEFAULT_CSP_POLICY,
    vary_header: str | None = None,
) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return build_problem_response(
            request,
            status_code=exc.status_code,
            code=exc.code,
            detail=exc.detail,
            headers=exc.headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _STATUS_CODE_MAP.get(exc.status_code, "http_error")
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return build_problem_response(
            request,
            status_code=exc.status_code,
            code=code,
            detail=detail,
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        raw_errors = exc.errors()
        if _is_json_decode_error(raw_errors):
            return build_problem_response(
                request,
                status_code=status.HTTP_400_BAD_REQUEST,
                code="bad_request",
                detail="Malformed JSON request body.",
            )
        error_items = parse_validation_error_items(raw_errors)
        messages = [f"{item.field}: {item.message}" if item.field else item.message for item in error_items]
        detail = "; ".join(messages) if messages else "Request validation failed."
        return build_problem_response(
            request,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="validation_error",
            detail=detail,
            errors=error_items,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        trace_id = resolve_request_trace_id(request)
        logger.error(
            "처리되지 않은 HTTP 예외 발생 (%s %s): %s",
            request.method,
            request.url.path,
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
            extra={
                "event": "unhandled_http_error",
                "method": request.method,
                "path": request.url.path,
                "trace_id": trace_id,
            },
        )
        fallback_headers = build_fallback_error_headers(
            request.url.path,
            trace_id=trace_id,
            csp_policy=csp_policy,
            vary_header=vary_header,
        )
        return build_problem_response(
            request,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="internal_error",
            detail="An internal server error occurred.",
            headers=fallback_headers,
            trace_id=trace_id,
        )

    install_problem_details_openapi(app)


def _rewrite_openapi_error_responses(schema: dict[str, Any]) -> None:
    components = schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})

    problem_schema = ProblemDetailResponse.model_json_schema(ref_template="#/components/schemas/{model}")
    problem_defs = problem_schema.pop("$defs", {})
    for def_name, def_schema in problem_defs.items():
        schemas[def_name] = def_schema
    schemas["ProblemDetailResponse"] = problem_schema
    schemas["ValidationErrorItem"] = ValidationErrorItem.model_json_schema(ref_template="#/components/schemas/{model}")

    problem_ref = {"$ref": "#/components/schemas/ProblemDetailResponse"}
    paths = schema.get("paths", {})
    for path_key, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        for method_key, operation in path_item.items():
            if not isinstance(operation, dict):
                continue
            responses = operation.get("responses")
            if not isinstance(responses, dict):
                continue
            for status_key, resp_obj in list(responses.items()):
                if not isinstance(resp_obj, dict) or not (status_key.startswith(("4", "5"))):
                    continue
                # /ready 503은 프로브 전용 ReadyResponse 계약을 유지한다.
                if path_key == "/ready" and method_key.lower() == "get" and status_key == "503":
                    continue
                resp_obj["content"] = {PROBLEM_JSON_MEDIA_TYPE: {"schema": problem_ref}}

    schemas.pop("HTTPValidationError", None)
    schemas.pop("ValidationError", None)


def install_problem_details_openapi(app: FastAPI) -> None:
    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            routes=app.routes,
        )
        _rewrite_openapi_error_responses(openapi_schema)
        app.openapi_schema = openapi_schema
        return app.openapi_schema

    app.openapi = custom_openapi  # type: ignore[method-assign]  # FastAPI 공식 OpenAPI 커스터마이징 패턴
