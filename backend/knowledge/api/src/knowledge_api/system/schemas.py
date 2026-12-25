from __future__ import annotations

from typing import Literal

from shared.http.schemas import BaseResponse


class RetrievalHealthResponse(BaseResponse):
    status: Literal["ok"] = "ok"
    service: str = "knowledge-api"


class RetrievalReadyResponse(BaseResponse):
    status: Literal["ready", "not_ready"]
    knowledge_db: Literal["ok", "error"]
