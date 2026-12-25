from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ops.api.core.validators import reject_nul_char, require_non_blank, strip_non_blank
from app.shared.http.schemas import BaseRequest, BaseResponse, CursorPageRequest, CursorPageResponse

DEFAULT_THREAD_LIST_LIMIT = 20
MAX_THREAD_LIST_LIMIT = 100
DEFAULT_HISTORY_LIST_LIMIT = 100
MAX_HISTORY_LIST_LIMIT = 500


class ChatHistoryCursorRequest(CursorPageRequest):
    limit: int = Field(default=DEFAULT_HISTORY_LIST_LIMIT, ge=1, le=MAX_HISTORY_LIST_LIMIT)


class ChatStreamRequest(BaseRequest):
    thread_id: UUID | None = None
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def validate_non_blank_message(cls, value: str) -> str:
        return require_non_blank(value, "message")

    @field_validator("thread_id", mode="before")
    @classmethod
    def normalize_thread_id(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class ChatResumeRequest(BaseRequest):
    thread_id: UUID
    approval_id: str = Field(min_length=1, max_length=128)
    decision: Literal["approve", "reject"]
    comment: str | None = Field(default=None, max_length=500)

    @field_validator("thread_id", mode="before")
    @classmethod
    def normalize_thread_id(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("approval_id")
    @classmethod
    def validate_approval_id(cls, value: str) -> str:
        return strip_non_blank(value, "approval_id")

    @field_validator("comment")
    @classmethod
    def normalize_comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        reject_nul_char(value, "comment")
        stripped = value.strip()
        return stripped or None


class StatusEventPayload(BaseResponse):
    thread_id: str
    node: str


class TokenEventPayload(BaseResponse):
    content: str


class SourceItemPayload(BaseResponse):
    source_id: str
    source_type: str
    title: str
    score: float = Field(allow_inf_nan=False)


class AuditSourceSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    source_type: str
    source_key: str
    source_version: int
    chunk_index: int
    title: str
    score: float = Field(allow_inf_nan=False)
    content_hash: str


class SourcesEventPayload(BaseResponse):
    items: list[SourceItemPayload] = Field(default_factory=list)


class ApprovalRequiredEventPayload(BaseResponse):
    thread_id: str
    approval_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class DoneEventPayload(BaseResponse):
    thread_id: str
    trace_id: str
    stop_reason: str
    iterations: int
    latency_ms: int


class ErrorEventPayload(BaseResponse):
    code: str
    message: str
    retryable: bool = False
    partial: bool = False


class ChatHistoryItem(BaseResponse):
    turn_id: str
    role: Literal["user", "assistant"]
    content: str
    trace_id: str | None = None
    sources_json: list[AuditSourceSnapshot] = Field(default_factory=list)
    latency_ms: int | None = None
    created_at: datetime


class ChatHistoryResponse(CursorPageResponse[ChatHistoryItem]):
    thread_id: str


class ChatThreadItem(BaseResponse):
    thread_id: str
    title: str
    created_at: datetime
    updated_at: datetime


class ChatThreadListResponse(CursorPageResponse[ChatThreadItem]):
    pass
