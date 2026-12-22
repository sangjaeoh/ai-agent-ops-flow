"""FastMCP 서버 라우트·도구 등록 및 트레이스 래퍼 헬퍼(`app/shared` 비의존)."""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from fastmcp import FastMCP
from fastmcp.tools.function_tool import FunctionTool
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_server.database import check_mcp_engine_health
from mcp_server.log_config import trace_id_var
from mcp_server.tools.external_tools import (
    get_kr_holidays_and_workdays_impl,
    send_team_webhook_impl,
)
from mcp_server.tools.rdb_tools import (
    get_board_stats_impl,
    get_employee_profile_impl,
    list_active_policies_impl,
)

if TYPE_CHECKING:
    from mcp_server.server import McpRuntime, McpServerSettings

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])
TraceBinder = Callable[[], tuple[str | None, Any]]


class TracedToolFactory(Protocol):
    def __call__[F: Callable[..., Awaitable[Any]]](self, tool_name: str) -> Callable[[F], F]: ...


def _extract_result_log_fields(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    return {field: result[field] for field in ("source", "channel_key", "status") if field in result}


def make_traced_tool_decorator(
    logger: logging.Logger,
    bind_trace_id: TraceBinder,
) -> TracedToolFactory:
    """각 FastMCP 도구 실행에 trace_id 바인딩 및 구조화 JSON 로그를 부여하는 데코레이터 팩토리를 반환한다."""

    def _traced_tool(tool_name: str) -> Callable[[F], F]:
        def _decorator(func: F) -> F:
            @functools.wraps(func)
            async def _wrapper(*args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                trace_id, token = bind_trace_id()
                try:
                    result = await func(*args, **kwargs)
                    extra: dict[str, Any] = {
                        "event": "mcp_tool_call",
                        "tool_name": tool_name,
                        "trace_id": trace_id,
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                        **_extract_result_log_fields(result),
                    }
                    logger.info("MCP 도구 실행 완료: %s", tool_name, extra=extra)
                    return result
                except Exception as exc:
                    logger.error(
                        "MCP 도구 실행 실패 (%s): %s",
                        tool_name,
                        exc,
                        exc_info=(type(exc), exc, exc.__traceback__),
                        extra={
                            "event": "mcp_tool_error",
                            "tool_name": tool_name,
                            "trace_id": trace_id,
                            "latency_ms": int((time.perf_counter() - started) * 1000),
                        },
                    )
                    raise
                finally:
                    with suppress(ValueError):
                        trace_id_var.reset(token)

            return _wrapper  # type: ignore[return-value]

        return _decorator

    return _traced_tool


def register_health_routes(mcp: FastMCP, runtime: McpRuntime) -> None:
    """`/health`와 `/ready` HTTP 헬스체크 라우트를 FastMCP 인스턴스에 등록한다."""

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @mcp.custom_route("/ready", methods=["GET"])
    async def ready_check(_request: Request) -> JSONResponse:
        healthy, reason = await check_mcp_engine_health(runtime.engine, timeout_sec=3.0)
        if not healthy:
            return JSONResponse(
                {"status": "not_ready", "reason": reason or "database_unavailable"},
                status_code=503,
                headers={"Retry-After": "5"},
            )
        return JSONResponse({"status": "ready"})


def register_mcp_tools(
    mcp: FastMCP,
    *,
    runtime: McpRuntime,
    cfg: McpServerSettings,
    webhook_channels: dict[str, str],
    holidays_path: Path,
    holidays_span: str,
    traced_tool: TracedToolFactory,
) -> None:
    """5개의 읽기/알림 FastMCP 도구를 등록한다."""
    _register_rdb_tools(mcp, runtime=runtime, traced_tool=traced_tool)
    _register_holiday_tool(
        mcp,
        runtime=runtime,
        nager_base_url=cfg.nager_api_base_url,
        holidays_path=holidays_path,
        holidays_span=holidays_span,
        traced_tool=traced_tool,
    )
    _register_webhook_tool(
        mcp,
        runtime=runtime,
        webhook_channels=webhook_channels,
        traced_tool=traced_tool,
    )


def _register_rdb_tools(
    mcp: FastMCP,
    *,
    runtime: McpRuntime,
    traced_tool: TracedToolFactory,
) -> None:
    @mcp.tool(
        name="get_employee_profile",
        description=(
            "Look up an employee's operational profile (department, role, remaining leave days, "
            "and monthly expense budget) from active read-only view ops.v_employee_ops_profile."
        ),
    )
    @traced_tool("get_employee_profile")
    async def get_employee_profile(emp_code: str) -> dict[str, Any]:
        return await get_employee_profile_impl(runtime.require_engine(), emp_code=emp_code)

    @mcp.tool(
        name="get_board_stats",
        description=(
            "Retrieve active board post statistics (total count, category breakdown, recent titles) "
            "from active read-only view ops.v_active_board_posts."
        ),
    )
    @traced_tool("get_board_stats")
    async def get_board_stats(days: int = 30, category: str | None = None) -> dict[str, Any]:
        return await get_board_stats_impl(runtime.require_engine(), days=days, category=category)

    @mcp.tool(
        name="list_active_policies",
        description=(
            "List currently active company policies (doc_code, title, version, effective_date) "
            "from active read-only view ops.v_active_policies."
        ),
    )
    @traced_tool("list_active_policies")
    async def list_active_policies() -> list[dict[str, Any]]:
        return await list_active_policies_impl(runtime.require_engine())


def _register_holiday_tool(
    mcp: FastMCP,
    *,
    runtime: McpRuntime,
    nager_base_url: str,
    holidays_path: Path,
    holidays_span: str,
    traced_tool: TracedToolFactory,
) -> None:
    @mcp.tool(
        name="get_kr_holidays_and_workdays",
        description=(
            "Calculate South Korean public holidays and deduplicated workdays (inclusive of start_date "
            f"and end_date, YYYY-MM-DD) using Nager.Date API with local {holidays_span} JSON fallback."
        ),
    )
    @traced_tool("get_kr_holidays_and_workdays")
    async def get_kr_holidays_and_workdays(start_date: str, end_date: str) -> dict[str, Any]:
        return await get_kr_holidays_and_workdays_impl(
            start_date=start_date,
            end_date=end_date,
            nager_base_url=nager_base_url,
            local_holidays_path=holidays_path,
            http_client=runtime.http_client,
            trace_id=trace_id_var.get(),
        )


def _register_webhook_tool(
    mcp: FastMCP,
    *,
    runtime: McpRuntime,
    webhook_channels: dict[str, str],
    traced_tool: TracedToolFactory,
) -> None:
    allowed_channel_keys = sorted(webhook_channels.keys())
    channels_desc = ", ".join(allowed_channel_keys) if allowed_channel_keys else "none configured"

    @traced_tool("send_team_webhook")
    async def send_team_webhook(
        channel_key: str,
        title: str,
        message: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await send_team_webhook_impl(
            channel_key=channel_key,
            title=title,
            message=message,
            idempotency_key=idempotency_key,
            webhook_channels=webhook_channels,
            http_client=runtime.http_client,
            trace_id=trace_id_var.get(),
        )

    # PEP 563(`from __future__ import annotations`) 환경에서 지역 Literal을 피하고
    # FunctionTool JSON Schema의 `channel_key.enum`을 WEBHOOK_CHANNELS_JSON 키에서 동적 주입한다.
    send_webhook_tool = FunctionTool.from_function(
        send_team_webhook,
        name="send_team_webhook",
        description=(
            "Send a notification to an allowlisted internal team webhook channel "
            f"({channels_desc}) with deterministic X-Idempotency-Key."
        ),
    )
    if allowed_channel_keys:
        props = send_webhook_tool.parameters.get("properties")
        if isinstance(props, dict) and isinstance(props.get("channel_key"), dict):
            props["channel_key"]["enum"] = allowed_channel_keys
    mcp.add_tool(send_webhook_tool)
