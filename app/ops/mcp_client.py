from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable

import httpx
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.interceptors import MCPToolCallRequest, MCPToolCallResult
from langchain_mcp_adapters.sessions import Connection, StreamableHttpConnection
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, TextContent

from app.ops.observability import observed_span
from app.shared.logging import inject_trace_id_header, trace_id_var

logger = logging.getLogger(__name__)

DEFAULT_MCP_SERVER_NAME = "ops_mcp"


def _iter_leaf_exceptions(exc: BaseException) -> list[BaseException]:
    """중첩된 ExceptionGroup(anyio 태스크 그룹 등)을 최하위 예외 목록으로 평탄화한다."""
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.extend(_iter_leaf_exceptions(sub))
        return leaves
    return [exc]


def _classify_mcp_exception(exc: BaseException) -> tuple[str, str, bool]:
    """MCP 전송·세션 예외를 `(error_code, summary, retryable)` 튜플로 분류한다."""
    leaves = _iter_leaf_exceptions(exc)
    for leaf in leaves:
        if isinstance(leaf, (httpx.TimeoutException, TimeoutError)):
            return ("mcp_timeout", f"{type(leaf).__name__}: {leaf}", True)
    for leaf in leaves:
        if isinstance(leaf, (httpx.ConnectError, httpx.HTTPError, ConnectionError, OSError)):
            return ("mcp_transport_error", f"{type(leaf).__name__}: {leaf}", True)
    for leaf in leaves:
        if isinstance(leaf, McpError):
            return ("mcp_session_error", f"McpError: {leaf}", False)
    primary = leaves[0] if leaves else exc
    return ("mcp_tool_error", f"{type(primary).__name__}: {primary}", False)


async def mcp_transport_error_interceptor(
    request: MCPToolCallRequest,
    handler: Callable[[MCPToolCallRequest], Awaitable[MCPToolCallResult]],
) -> MCPToolCallResult:
    """MCP 전송·세션 예외를 구조화된 오류 결과로 변환한다.

    `CallToolResult(isError=True, ...)`를 반환하면 `MultiServerMCPClient`
    (`handle_tool_errors=True`)가 원본 `tool_call_id`를 유지한 `ToolMessage(status="error")`로 감싼다.
    """
    with observed_span(name="mcp_client_call", as_type="tool") as span:
        try:
            result = await handler(request)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except BaseException as exc:
            leaves = _iter_leaf_exceptions(exc)
            if any(isinstance(leaf, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)) for leaf in leaves):
                raise

            error_code, summary, retryable = _classify_mcp_exception(exc)
            span.set_error(
                metadata={
                    "tool_name": request.name,
                    "is_error": True,
                    "error_code": error_code,
                    "retryable": retryable,
                    "latency_ms": span.elapsed_ms,
                },
                status_message=f"{error_code}: {summary}",
            )
            logger.warning(
                "MCP 도구 호출 실패 (tool=%s, code=%s): %s",
                request.name,
                error_code,
                summary,
                extra={
                    "event": "mcp_tool_transport_error",
                    "tool_name": request.name,
                    "error_code": error_code,
                    "trace_id": trace_id_var.get(),
                },
            )
            payload = json.dumps(
                {
                    "error_code": error_code,
                    "tool_name": request.name,
                    "message": f"MCP tool '{request.name}' failed: {summary}",
                    "retryable": retryable,
                },
                ensure_ascii=False,
            )
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=payload)],
            )

        is_error = bool(getattr(result, "isError", False))
        meta = {
            "tool_name": request.name,
            "is_error": is_error,
            "latency_ms": span.elapsed_ms,
        }
        if is_error:
            span.set_error(
                metadata=meta,
                status_message=f"MCP tool '{request.name}' returned isError=True",
            )
        else:
            span.set_result(metadata=meta)
        return result


class McpClient:
    """타임아웃, Bearer 인증, X-Trace-Id 훅을 적용한 MultiServerMCPClient 기반 Streamable HTTP MCP 클라이언트."""

    def __init__(
        self,
        *,
        server_url: str,
        api_token: str,
        enabled: bool = True,
        server_name: str = DEFAULT_MCP_SERVER_NAME,
        connect_timeout_sec: float = 2.0,
        read_timeout_sec: float = 10.0,
        write_timeout_sec: float = 10.0,
        pool_timeout_sec: float = 5.0,
        retry_cooldown_sec: float = 5.0,
        empty_tools_retry_sec: float = 60.0,
    ) -> None:
        self._server_url = server_url.strip()
        self._api_token = api_token.strip()
        self._enabled = enabled
        self._server_name = server_name
        self._connect_timeout_sec = connect_timeout_sec
        self._read_timeout_sec = read_timeout_sec
        self._write_timeout_sec = write_timeout_sec
        self._pool_timeout_sec = pool_timeout_sec
        self._retry_cooldown_sec = max(0.0, float(retry_cooldown_sec))
        self._empty_tools_retry_sec = max(0.0, float(empty_tools_retry_sec))

        self._tools: list[BaseTool] = []
        self._loaded = False
        self._last_failed_monotonic: float | None = None
        self._last_empty_loaded_monotonic: float | None = None
        self._load_lock = asyncio.Lock()
        self._client: MultiServerMCPClient | None = None

        if self._enabled and self._server_url:
            connections: dict[str, Connection] = dict(self.build_connections())
            self._client = MultiServerMCPClient(
                connections=connections,
                tool_interceptors=[mcp_transport_error_interceptor],
                handle_tool_errors=True,
            )

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def server_url(self) -> str:
        return self._server_url

    @property
    def timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self._connect_timeout_sec,
            read=self._read_timeout_sec,
            write=self._write_timeout_sec,
            pool=self._pool_timeout_sec,
        )

    def create_httpx_client(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        """타임아웃, Bearer 인증, X-Trace-Id 훅을 강제하는 StreamableHttpConnection용 httpx 팩토리."""
        del timeout  # 고정 타임아웃 예산 적용 (connect=2s, read=10s, write=10s, pool=5s)
        merged_headers: dict[str, str] = dict(headers or {})
        if self._api_token:
            merged_headers["Authorization"] = f"Bearer {self._api_token}"
        return httpx.AsyncClient(
            headers=merged_headers,
            timeout=self.timeout,
            auth=auth,
            event_hooks={"request": [inject_trace_id_header]},
        )

    def build_connections(self) -> dict[str, StreamableHttpConnection]:
        """MultiServerMCPClient에 넘길 서버별 StreamableHttpConnection 매핑을 생성한다."""
        headers: dict[str, str] = {}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        connection: StreamableHttpConnection = {
            "transport": "streamable_http",
            "url": self._server_url,
            "headers": headers,
            "timeout": self._read_timeout_sec,
            "sse_read_timeout": self._read_timeout_sec,
            "httpx_client_factory": self.create_httpx_client,
        }
        return {self._server_name: connection}

    async def load_tools(self) -> list[BaseTool]:
        """`mcp-server`에서 도구 목록을 조회한다. 일시 연결 장애 시 fail-open 처리해 `api` 기동을 막지 않는다."""
        if not self._enabled or self._client is None:
            return []

        async with self._load_lock:
            try:
                loaded = await self._client.get_tools()
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
                raise
            except BaseException as exc:
                leaves = _iter_leaf_exceptions(exc)
                if any(
                    isinstance(leaf, (asyncio.CancelledError, KeyboardInterrupt, SystemExit))
                    for leaf in leaves
                ):
                    raise
                error_code, summary, _retryable = _classify_mcp_exception(exc)
                logger.warning(
                    "MCP 도구 목록 조회 실패 (url=%s, code=%s): %s",
                    self._server_url,
                    error_code,
                    summary,
                    extra={
                        "event": "mcp_tool_discovery_failed",
                        "error_code": error_code,
                        "trace_id": trace_id_var.get(),
                    },
                )
                self._loaded = False
                self._last_failed_monotonic = time.monotonic()
                self._last_empty_loaded_monotonic = None
                return []

            self._tools = list(loaded)
            self._loaded = True
            self._last_failed_monotonic = None
            if not self._tools:
                self._last_empty_loaded_monotonic = time.monotonic()
                logger.warning(
                    "MCP 서버가 노출한 도구가 0건임 (url=%s); %.0f초 후 재조회 예정",
                    self._server_url,
                    self._empty_tools_retry_sec,
                    extra={"event": "mcp_tools_empty", "tool_count": 0},
                )
            else:
                self._last_empty_loaded_monotonic = None
                logger.info(
                    "MCP 도구 %d건 로드 완료 (url=%s): %s",
                    len(self._tools),
                    self._server_url,
                    [t.name for t in self._tools],
                    extra={"event": "mcp_tools_loaded", "tool_count": len(self._tools)},
                )
            return list(self._tools)

    async def get_tools(self) -> list[BaseTool]:
        """캐시된 MCP 도구를 반환하고, 초기 실패·빈 도구 목록은 쿨다운 간격으로 지연 재시도한다."""
        if not self._enabled or self._client is None:
            return []
        if self._loaded and self._tools:
            return list(self._tools)
        if (
            self._loaded
            and not self._tools
            and self._last_empty_loaded_monotonic is not None
            and self._empty_tools_retry_sec > 0.0
            and (time.monotonic() - self._last_empty_loaded_monotonic) < self._empty_tools_retry_sec
        ):
            return []
        if (
            self._last_failed_monotonic is not None
            and self._retry_cooldown_sec > 0.0
            and (time.monotonic() - self._last_failed_monotonic) < self._retry_cooldown_sec
        ):
            return []
        return await self.load_tools()

    async def aclose(self) -> None:
        self._tools.clear()
        self._loaded = False
        self._last_failed_monotonic = None
        self._last_empty_loaded_monotonic = None
