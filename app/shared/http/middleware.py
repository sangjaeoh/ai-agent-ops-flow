from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.shared.runtime.logging import trace_id_var

_HEX_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")

OnRequestCompleteCallback = Callable[[Scope, int, float, str], None]


def resolve_trace_id(header_value: str | None) -> str:
    incoming = (header_value or "").strip()
    if incoming and _HEX_32_RE.fullmatch(incoming):
        return incoming.lower()
    return uuid.uuid4().hex


DEFAULT_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
DEFAULT_CSP_EXEMPT_PATHS: tuple[str, ...] = ("/docs", "/docs/oauth2-redirect", "/redoc")
DEFAULT_API_CACHE_PREFIXES: tuple[str, ...] = ("/api/v1/", "/v1/")


def _is_csp_exempt(path: str, exempt_paths: tuple[str, ...]) -> bool:
    if path in exempt_paths:
        return True
    return path.startswith(("/docs/", "/redoc/"))


def _append_vary_value(existing: str | None, value: str) -> str:
    if not existing:
        return value
    parts = [part.strip() for part in existing.split(",") if part.strip()]
    if any(part.lower() == value.lower() for part in parts):
        return existing
    return ", ".join([*parts, value])


def build_fallback_error_headers(
    path: str,
    *,
    trace_id: str,
    csp_policy: str | None,
    vary_header: str | None,
    csp_exempt_paths: tuple[str, ...] = DEFAULT_CSP_EXEMPT_PATHS,
    api_cache_prefixes: tuple[str, ...] = DEFAULT_API_CACHE_PREFIXES,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "X-Trace-Id": trace_id,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
    cleaned_csp = csp_policy.strip() if csp_policy else None
    if cleaned_csp and not _is_csp_exempt(path, csp_exempt_paths):
        headers["Content-Security-Policy"] = cleaned_csp
    if path.startswith(api_cache_prefixes):
        if vary_header:
            headers["Cache-Control"] = "private, no-store"
            headers["Vary"] = vary_header
        else:
            headers["Cache-Control"] = "no-store"
    return headers


class SecurityHeadersMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        csp_policy: str | None = DEFAULT_CSP_POLICY,
        csp_exempt_paths: tuple[str, ...] = DEFAULT_CSP_EXEMPT_PATHS,
        api_cache_prefixes: tuple[str, ...] = DEFAULT_API_CACHE_PREFIXES,
        vary_header: str | None = None,
    ) -> None:
        self.app = app
        self._csp_policy = csp_policy.strip() if csp_policy else None
        self._csp_exempt_paths = csp_exempt_paths
        self._api_cache_prefixes = api_cache_prefixes
        self._vary_header = vary_header.strip() if vary_header else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        apply_csp = bool(self._csp_policy) and not _is_csp_exempt(path, self._csp_exempt_paths)
        is_api_path = path.startswith(self._api_cache_prefixes)

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable_headers = MutableHeaders(scope=message)
                if "x-content-type-options" not in mutable_headers:
                    mutable_headers["X-Content-Type-Options"] = "nosniff"
                if "x-frame-options" not in mutable_headers:
                    mutable_headers["X-Frame-Options"] = "DENY"
                if "referrer-policy" not in mutable_headers:
                    mutable_headers["Referrer-Policy"] = "no-referrer"
                if apply_csp and self._csp_policy is not None and "content-security-policy" not in mutable_headers:
                    mutable_headers["Content-Security-Policy"] = self._csp_policy
                if is_api_path:
                    if "cache-control" not in mutable_headers:
                        mutable_headers["Cache-Control"] = "private, no-store" if self._vary_header else "no-store"
                    if self._vary_header:
                        mutable_headers["Vary"] = _append_vary_value(mutable_headers.get("vary"), self._vary_header)
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


class TraceIdMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        on_request_complete: OnRequestCompleteCallback | None = None,
    ) -> None:
        self.app = app
        self._on_request_complete = on_request_complete

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        trace_id = resolve_trace_id(headers.get("x-trace-id"))
        # WHY: ServerErrorMiddleware(500)는 TraceIdMiddleware 바깥에서 실행되므로 state에 사본을 남겨 trace_id 유실을 막는다.
        scope.setdefault("state", {})["trace_id"] = trace_id
        token = trace_id_var.set(trace_id)
        started = time.perf_counter()
        status_code = 500
        content_type = ""

        async def send_with_trace_id(message: Message) -> None:
            nonlocal status_code, content_type
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                mutable_headers = MutableHeaders(scope=message)
                content_type = mutable_headers.get("content-type", "")
                if "x-trace-id" not in mutable_headers:
                    mutable_headers["X-Trace-Id"] = trace_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_trace_id)
        finally:
            if self._on_request_complete is not None:
                duration_sec = max(0.0, time.perf_counter() - started)
                self._on_request_complete(scope, status_code, duration_sec, content_type)
            trace_id_var.reset(token)
