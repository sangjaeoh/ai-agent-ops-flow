from __future__ import annotations

from typing import Literal

from shared.http.schemas import BaseResponse


class HealthResponse(BaseResponse):
    status: Literal["ok"] = "ok"
    service: str = "ops-api"


class ReadyResponse(BaseResponse):
    status: Literal["ready", "not_ready"]
    ops_db: Literal["ok", "error"]
    draining: bool = False
