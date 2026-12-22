from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.shared.logging import trace_id_var

_HEX_32_RE = re.compile(r"^[0-9a-fA-F]{32}$")

OnRequestCompleteCallback = Callable[[Scope, int, float, str], None]


def resolve_trace_id(header_value: str | None) -> str:
    """소문자 32자리 16진수 W3C trace_id를 반환하고, 비어 있거나 형식이 맞지 않으면 새 uuid4 hex를 발급한다."""
    incoming = (header_value or "").strip()
    if incoming and _HEX_32_RE.fullmatch(incoming):
        return incoming.lower()
    return uuid.uuid4().hex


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
