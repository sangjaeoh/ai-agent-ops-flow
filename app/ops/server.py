from __future__ import annotations

import asyncio
import logging
from types import FrameType
from typing import Any

import uvicorn
from fastapi import FastAPI

from app.ops.core.config import OpsSettings, get_ops_settings
from app.ops.main import create_app
from app.shared.runtime.logging import configure_logging

logger = logging.getLogger(__name__)


class DrainingUvicornServer(uvicorn.Server):
    """종료 시 `/ready` 503 전환과 90초 정상 드레인 신호를 처리하는 PID 1 Uvicorn 서버."""

    def __init__(self, config: uvicorn.Config, fastapi_app: FastAPI) -> None:
        super().__init__(config)
        self._fastapi_app = fastapi_app
        self._loop: asyncio.AbstractEventLoop | None = None

    async def startup(self, sockets: list[Any] | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        await super().startup(sockets=sockets)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        runtime = getattr(self._fastapi_app.state, "runtime", None)
        if runtime is not None:
            runtime.begin_drain(self._loop)
        super().handle_exit(sig, frame)


def create_server(
    *,
    fastapi_app: FastAPI | None = None,
    settings: OpsSettings | None = None,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> DrainingUvicornServer:
    existing_runtime = getattr(fastapi_app.state, "runtime", None) if fastapi_app is not None else None
    app_settings = (
        settings or (existing_runtime.settings if existing_runtime is not None else None) or get_ops_settings()
    )
    target_app = fastapi_app or create_app(settings=app_settings)
    config = uvicorn.Config(
        app=target_app,
        host=host,
        port=port,
        log_config=None,
        timeout_lame_duck=app_settings.lame_duck_timeout_sec,
        timeout_graceful_shutdown=app_settings.sse_drain_timeout_sec + 5,
    )
    return DrainingUvicornServer(config=config, fastapi_app=target_app)


def main() -> None:
    settings = get_ops_settings()
    configure_logging(
        settings.service_name,
        settings.log_level,
        log_format=settings.log_format,
        app_env=settings.app_env,
    )
    server = create_server(settings=settings)
    server.run()


if __name__ == "__main__":
    main()
