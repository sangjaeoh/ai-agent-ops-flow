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
    """소문자 32자리 16진수 W3C trace_id를 반환하고, 비어 있거나 형식이 맞지 않으면 새 uuid4 hex를 발급한다."""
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


class SecurityHeadersMiddleware:
    """X-Content-Type-Options, X-Frame-Options, Referrer-Policy 및 경로별 CSP를 주입하는 순수 ASGI 미들웨어."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        csp_policy: str | None = DEFAULT_CSP_POLICY,
        csp_exempt_paths: tuple[str, ...] = DEFAULT_CSP_EXEMPT_PATHS,
    ) -> None:
        self.app = app
        self._csp_policy = csp_policy.strip() if csp_policy else None
        self._csp_exempt_paths = csp_exempt_paths

    def _is_csp_exempt(self, path: str) -> bool:
        if path in self._csp_exempt_paths:
            return True
        return path.startswith("/docs/") or path.startswith("/redoc/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        apply_csp = bool(self._csp_policy) and not self._is_csp_exempt(path)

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
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


class TraceIdMiddleware:
    """정규화한 W3C X-Trace-Id 전파와 요청 완료 콜백을 처리하는 순수 ASGI 미들웨어."""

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
