from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "api"


class ReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    ops_db: Literal["ok", "error"]
    draining: bool = False
