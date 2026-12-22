from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import Request
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

SSE_STREAM_ROUTE_PATHS: frozenset[str] = frozenset({"/api/v1/chat/stream", "/api/v1/chat/resume"})

HTTP_REQUEST_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    15.0,
)
SSE_STREAM_DURATION_BUCKETS: tuple[float, ...] = (
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    20.0,
    30.0,
    45.0,
    60.0,
    90.0,
)
SSE_TTFT_BUCKETS: tuple[float, ...] = (
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    15.0,
    20.0,
    30.0,
)


class MetricsRegistry:
    """`api` FastAPI 인스턴스 전용으로 격리된 Prometheus 메트릭 레지스트리."""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        self.active_sse_connections = Gauge(
            "api_active_sse_connections",
            "Current number of active SSE chat connections served by this api pod.",
            registry=self.registry,
        )
        self.http_requests_total = Counter(
            "api_http_requests_total",
            "Total HTTP requests handled by the api service.",
            labelnames=("method", "path", "status"),
            registry=self.registry,
        )
        self.rag_unavailable_total = Counter(
            "api_rag_unavailable_total",
            "Total RAG tool invocations that failed closed with RAG_SERVICE_UNAVAILABLE.",
            registry=self.registry,
        )
        self.db_pool_exhausted_total = Counter(
            "api_db_pool_exhausted_total",
            "Total requests rejected with 503 due to DB connection pool acquisition timeout.",
            registry=self.registry,
        )
        self.lock_lost_total = Counter(
            "api_lock_lost_total",
            "Total active chat streams terminated due to distributed thread lock loss.",
            registry=self.registry,
        )
        self.lock_backend_unavailable_total = Counter(
            "api_lock_backend_unavailable_total",
            "Total chat write requests rejected with 503 due to Redis lock backend errors.",
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "api_http_request_duration_seconds",
            "REST HTTP request latency in seconds (excludes /metrics and SSE endpoints).",
            labelnames=("method", "path"),
            buckets=HTTP_REQUEST_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.sse_stream_duration_seconds = Histogram(
            "api_sse_stream_duration_seconds",
            "End-to-end duration in seconds of established text/event-stream SSE chat sessions.",
            labelnames=("path",),
            buckets=SSE_STREAM_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.sse_ttft_seconds = Histogram(
            "api_sse_ttft_seconds",
            "Time to first emitted chat token in seconds for SSE chat streams.",
            labelnames=("path",),
            buckets=SSE_TTFT_BUCKETS,
            registry=self.registry,
        )

    def render(self) -> tuple[bytes, str]:
        return generate_latest(self.registry), CONTENT_TYPE_LATEST


def normalize_route_path(request_or_scope: Request | Mapping[str, Any]) -> str:
    """라벨 카디널리티 폭증을 막기 위해 HTTP 경로를 FastAPI 라우트 템플릿으로 정규화한다."""
    scope = request_or_scope.scope if isinstance(request_or_scope, Request) else request_or_scope
    route = scope.get("route")
    template = getattr(route, "path", None)
    if isinstance(template, str) and template:
        return template
    return "__unmatched__"
