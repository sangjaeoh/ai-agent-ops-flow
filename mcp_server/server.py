from __future__ import annotations

import logging
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_server.core.config import McpServerSettings, validate_mcp_settings
from mcp_server.core.database import check_mcp_engine_health
from mcp_server.core.logging import configure_mcp_logging
from mcp_server.core.runtime import McpRuntime, bind_request_trace_id, build_mcp_lifespan
from mcp_server.tools.external import (
    LOCAL_HOLIDAYS_PATH,
    format_verified_years_span,
    load_local_kr_holidays,
    parse_webhook_channels,
)
from mcp_server.tools.registry import (
    make_traced_tool_decorator,
    register_mcp_tools,
)


def register_health_routes(mcp: FastMCP, runtime: McpRuntime) -> None:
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


def create_mcp_server(settings: McpServerSettings | None = None) -> FastMCP:
    cfg = settings or McpServerSettings()
    validate_mcp_settings(cfg)
    webhook_channels = parse_webhook_channels(cfg.webhook_channels_json)
    holidays_path = Path(cfg.local_holidays_path.strip()) if cfg.local_holidays_path.strip() else LOCAL_HOLIDAYS_PATH
    holidays_span = format_verified_years_span(load_local_kr_holidays(holidays_path).keys())

    runtime = McpRuntime()
    logger = logging.getLogger("mcp_server.server")
    auth = StaticTokenVerifier(
        tokens={
            cfg.mcp_api_token.strip(): {
                "client_id": "ops-api",
                "scopes": ["tools"],
            }
        }
    )

    mcp = FastMCP(
        name="ai-agent-ops-mcp",
        auth=auth,
        lifespan=build_mcp_lifespan(cfg, runtime, logger),
    )

    register_health_routes(mcp, runtime)
    register_mcp_tools(
        mcp,
        runtime=runtime,
        cfg=cfg,
        webhook_channels=webhook_channels,
        holidays_path=holidays_path,
        holidays_span=holidays_span,
        traced_tool=make_traced_tool_decorator(logger, bind_request_trace_id),
    )
    return mcp


def main() -> None:
    settings = McpServerSettings()
    configure_mcp_logging(settings.service_name, settings.log_level)
    mcp = create_mcp_server(settings)
    mcp.run(
        transport="http",
        host=settings.mcp_host,
        port=settings.mcp_port,
        stateless_http=True,
        show_banner=False,
        uvicorn_config={"log_config": None, "timeout_graceful_shutdown": 10},
    )


if __name__ == "__main__":
    main()
