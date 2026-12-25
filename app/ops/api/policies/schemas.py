from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _strip_non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be blank")
    return stripped


class PolicyCreateRequest(BaseModel):
    doc_code: str = Field(min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=200)
    # WHY: 크기 상한 초과 본문이 422 대신 serialize_event_checked()의 413으로 처리되도록 max_length를 두지 않는다.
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

    id: UUID
    revision_id: UUID
    doc_code: str
    title: str
    version: int
    content_md: str
    effective_date: date
    is_active: bool
    created_at: datetime
