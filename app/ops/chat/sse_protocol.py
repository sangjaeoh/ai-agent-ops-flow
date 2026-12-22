from __future__ import annotations

import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import anyio
import httpx
from fastapi.responses import StreamingResponse
from langchain_core.exceptions import IncompleteStreamError
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError
from starlette.types import Receive, Scope, Send

from app.ops.config import OpsSettings
from app.ops.domain.schemas import ErrorEventPayload
from app.ops.errors import DB_POOL_TIMEOUT_ERRORS
from app.ops.llm import LLMConfigurationError
from app.ops.locks import LockLease, ThreadLock, release_lock_bounded
from app.ops.metrics import MetricsRegistry

logger = logging.getLogger(__name__)

_STREAM_INTERRUPTION_ERRORS = (
    IncompleteStreamError,
    httpx.StreamError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.TimeoutException,
    APIConnectionError,
    APITimeoutError,
)
_RETRYABLE_UPSTREAM_HTTP_STATUSES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})


def format_sse(event: str, payload: dict[str, Any]) -> str:
    """RFC 8259 엄격 JSON(NaN/Infinity 금지)으로 단일 SSE 프레임을 직렬화한다."""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, allow_nan=False)}\n\n"


def is_stream_interruption_error(exc: Exception) -> bool:
    """업스트림 LLM 스트림 단절이나 재시도 가능한 5xx/429/408 오류인지 판별한다."""
    if isinstance(exc, _STREAM_INTERRUPTION_ERRORS):
        return True
    if isinstance(exc, APIStatusError):
        return exc.status_code in _RETRYABLE_UPSTREAM_HTTP_STATUSES
    if isinstance(exc, APIError):
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int):
            return status_code in _RETRYABLE_UPSTREAM_HTTP_STATUSES
        return True
    return False


@dataclass(frozen=True, slots=True)
class SseRuntimeConfig:
    """매 스트림 시작 시 `OpsSettings`에서 동적으로 읽어오는 SSE 실행 파라미터."""

    max_iterations: int
    compression_enabled: bool
    prune_trigger_messages: int
    prune_keep_messages: int
    simple_prune_threshold: int
    max_summary_tokens: int
    heartbeat_interval: float
    safety_margin: float
    keepalive_timeout: float | None

    @classmethod
    def from_settings(cls, settings: OpsSettings) -> SseRuntimeConfig:
        keepalive_raw = float(settings.sse_keepalive_interval_sec)
        return cls(
            max_iterations=int(settings.max_iterations),
            compression_enabled=bool(settings.compression_enabled),
            prune_trigger_messages=int(settings.prune_trigger_messages),
            prune_keep_messages=int(settings.prune_keep_messages),
            simple_prune_threshold=int(settings.simple_prune_threshold),
            max_summary_tokens=int(settings.max_summary_tokens),
            heartbeat_interval=float(settings.lock_heartbeat_interval_sec),
            safety_margin=float(settings.lock_safety_margin_sec),
            keepalive_timeout=keepalive_raw if keepalive_raw > 0 else None,
        )


def build_stream_error_frame(
    exc: Exception,
    *,
    thread_id: str,
    has_emitted_tokens: bool,
    metrics: MetricsRegistry | None,
) -> str:
    """그래프 스트림 실행 중 발생한 예외를 로깅하고 표준 SSE `error` 프레임으로 변환한다."""
    if isinstance(exc, DB_POOL_TIMEOUT_ERRORS):
        if metrics is not None:
            metrics.db_pool_exhausted_total.inc()
        logger.warning(
            "채팅 스트림 중 DB 커넥션 풀 고갈 (thread_id=%s): %s",
            thread_id,
            exc,
        )
        return format_sse(
            "error",
            ErrorEventPayload(
                code="db_pool_exhausted",
                message="Database connection pool is saturated. Please retry shortly.",
                retryable=True,
                partial=has_emitted_tokens,
            ).model_dump(),
        )

    if isinstance(exc, LLMConfigurationError):
        logger.error("채팅 스트림 중 LLM 설정 오류 발생: %s", exc)
        return format_sse(
            "error",
            ErrorEventPayload(
                code="configuration_error",
                message=str(exc),
                retryable=False,
                partial=False,
            ).model_dump(),
        )

    if is_stream_interruption_error(exc):
        logger.warning(
            "업스트림 LLM 스트림 중단 (thread_id=%s, partial=%s): %s",
            thread_id,
            has_emitted_tokens,
            exc,
        )
        return format_sse(
            "error",
            ErrorEventPayload(
                code="stream_interrupted",
                message="Response stream was interrupted before completion.",
                retryable=True,
                partial=has_emitted_tokens,
            ).model_dump(),
        )

    logger.error(
        "채팅 스트림 중 처리되지 않은 오류 발생 (thread_id=%s)",
        thread_id,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return format_sse(
        "error",
        ErrorEventPayload(
            code="stream_error",
            message="An internal error occurred while generating the response.",
            retryable=False,
            partial=has_emitted_tokens,
        ).model_dump(),
    )


class LockReleasingStreamingResponse(StreamingResponse):
    """분산 ThreadLock 리스 해제와 활성 SSE 연결 게이지 관리를 전담하는 StreamingResponse."""

    def __init__(
        self,
        *args: Any,
        thread_lock: ThreadLock,
        lease: LockLease,
        metrics: MetricsRegistry | None = None,
        close_timeout_sec: float = 2.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._thread_lock = thread_lock
        self._lease = lease
        self._metrics = metrics
        self._close_timeout_sec = close_timeout_sec
        self._released = False

    async def _release_once(self) -> None:
        if self._released:
            return
        self._released = True
        await release_lock_bounded(self._thread_lock, self._lease)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._metrics is not None:
            self._metrics.active_sse_connections.inc()
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._metrics is not None:
                self._metrics.active_sse_connections.dec()
            try:
                aclose = getattr(self.body_iterator, "aclose", None)
                if callable(aclose):
                    with anyio.move_on_after(self._close_timeout_sec, shield=True), suppress(Exception):
                        await aclose()
            finally:
                await self._release_once()
