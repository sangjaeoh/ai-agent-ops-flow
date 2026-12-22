from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class RetrievalHealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "retrieval-service"


class RetrievalReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    knowledge_db: Literal["ok", "error"]
