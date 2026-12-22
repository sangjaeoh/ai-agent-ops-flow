from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.shared.retrieval_contracts import SourceSyncStateSummary, WorkerSyncCounts

PostCategory = Literal["NOTICE", "QNA", "OPS"]


def _strip_non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be blank")
    return stripped


class ChatStreamRequest(BaseModel):
    thread_id: str | None = Field(default=None, max_length=64)
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def validate_non_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value

    @field_validator("thread_id")
    @classmethod
    def normalize_thread_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ChatResumeRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=64)
    approval_id: str = Field(min_length=1, max_length=128)
    decision: Literal["approve", "reject"]
    comment: str | None = Field(default=None, max_length=500)

    @field_validator("thread_id")
    @classmethod
    def validate_thread_id(cls, value: str) -> str:
        return _strip_non_blank(value, "thread_id")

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


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "api"


class ReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    ops_db: Literal["ok", "error"]
    draining: bool = False


class StatusEventPayload(BaseModel):
    thread_id: str
    node: str
    tier: Literal["fast", "main"] | None = None


class TokenEventPayload(BaseModel):
    content: str


class SourceItemPayload(BaseModel):
    source_id: str
    source_type: str
    title: str
    score: float = Field(allow_inf_nan=False)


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
    route: str
    stop_reason: str
    iterations: int
    latency_ms: int


class ErrorEventPayload(BaseModel):
    code: str
    message: str
    retryable: bool = False
    partial: bool = False


class PostCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    # 200 KiB UTF-8 초과 본문이 422 대신 serialize_event_checked()의 413으로 처리되도록 작은 max_length를 두지 않는다.
    content: str = Field(min_length=1)
    category: PostCategory
    department: str = Field(default="총무팀", min_length=1, max_length=64)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return _strip_non_blank(value, "title")

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        return _strip_non_blank(value, "content")

    @field_validator("department")
    @classmethod
    def validate_department(cls, value: str) -> str:
        return _strip_non_blank(value, "department")


class PostUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    # 200 KiB UTF-8 초과 본문이 422 대신 serialize_event_checked()의 413으로 처리되도록 작은 max_length를 두지 않는다.
    content: str = Field(min_length=1)
    category: PostCategory
    department: str | None = Field(default=None, min_length=1, max_length=64)
    version: int = Field(ge=1)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return _strip_non_blank(value, "title")

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        return _strip_non_blank(value, "content")

    @field_validator("department")
    @classmethod
    def validate_department(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_non_blank(value, "department")


class PostResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seed_key: str | None = None
    title: str
    content: str
    category: PostCategory
    department: str
    version: int
    is_deleted: bool
    created_at: datetime
    updated_at: datetime


class PolicyCreateRequest(BaseModel):
    doc_code: str = Field(min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=200)
    # 200 KiB UTF-8 초과 본문이 422 대신 serialize_event_checked()의 413으로 처리되도록 작은 max_length를 두지 않는다.
    content_md: str = Field(min_length=1)
    effective_date: date | None = None

    @field_validator("doc_code")
    @classmethod
    def validate_doc_code(cls, value: str) -> str:
        return _strip_non_blank(value, "doc_code")

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return _strip_non_blank(value, "title")

    @field_validator("content_md")
    @classmethod
    def validate_content_md(cls, value: str) -> str:
        return _strip_non_blank(value, "content_md")


class PolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    doc_code: str
    title: str
    version: int
    content_md: str
    effective_date: date
    is_active: bool
    created_at: datetime


class RagSyncStatusResponse(BaseModel):
    outbox_pending: int
    outbox_publishing: int
    outbox_dead_letter: int
    knowledge_status: Literal["ok", "unavailable"]
    worker_counts: WorkerSyncCounts | None = None
    recent_states: list[SourceSyncStateSummary] = Field(default_factory=list)


class ChatHistoryItem(BaseModel):
    turn_id: str
    role: Literal["user", "assistant"]
    content: str
    route: str | None = None
    trace_id: str | None = None
    sources_json: list[dict[str, Any]] = Field(default_factory=list)
    latency_ms: int | None = None
    created_at: datetime


class ChatHistoryResponse(BaseModel):
    thread_id: str
    items: list[ChatHistoryItem] = Field(default_factory=list)


class MemoryProfileItem(BaseModel):
    key: str
    text: str
    updated_at: str


class MemoryProfileResponse(BaseModel):
    user_id: str
    items: list[MemoryProfileItem] = Field(default_factory=list)
