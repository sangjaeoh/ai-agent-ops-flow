from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_THREAD_LIST_LIMIT = 20
MAX_THREAD_LIST_LIMIT = 100


def _strip_non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be blank")
    return stripped


class ChatStreamRequest(BaseModel):
    thread_id: UUID | None = None
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def validate_non_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value

    @field_validator("thread_id", mode="before")
    @classmethod
    def normalize_thread_id(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class ChatResumeRequest(BaseModel):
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
        return _strip_non_blank(value, "approval_id")

    @field_validator("comment")
    @classmethod
    def normalize_comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class StatusEventPayload(BaseModel):
    thread_id: str
    node: str


class TokenEventPayload(BaseModel):
    content: str


class SourceItemPayload(BaseModel):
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


class SourcesEventPayload(BaseModel):
    items: list[SourceItemPayload] = Field(default_factory=list)


class ApprovalRequiredEventPayload(BaseModel):
    thread_id: str
    approval_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class DoneEventPayload(BaseModel):
    thread_id: str
    trace_id: str
    stop_reason: str
    iterations: int
    latency_ms: int


class ErrorEventPayload(BaseModel):
    code: str
    message: str
    retryable: bool = False
    partial: bool = False


class ChatHistoryItem(BaseModel):
    turn_id: str
    role: Literal["user", "assistant"]
    content: str
    trace_id: str | None = None
    sources_json: list[AuditSourceSnapshot] = Field(default_factory=list)
    latency_ms: int | None = None
    created_at: datetime


class ChatHistoryResponse(BaseModel):
    thread_id: str
    items: list[ChatHistoryItem] = Field(default_factory=list)


class ChatThreadItem(BaseModel):
    thread_id: str
    title: str
    created_at: datetime
    updated_at: datetime


class ChatThreadListResponse(BaseModel):
    items: list[ChatThreadItem] = Field(default_factory=list)
