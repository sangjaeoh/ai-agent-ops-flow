from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from app.ops.api.core.validators import strip_non_blank
from app.shared.http.schemas import BaseRequest, BaseResponse, PageRequest, PageResponse

PostCategory = Literal["NOTICE", "QNA", "OPS"]


class PostListRequest(PageRequest):
    category: PostCategory | None = None


class PostCreateRequest(BaseRequest):
    title: str = Field(min_length=1, max_length=200)
    # WHY: 크기 상한 초과 본문이 422 대신 serialize_event_checked()의 413으로 처리되도록 max_length를 두지 않는다.
    content: str = Field(min_length=1)
    category: PostCategory
    dept_code: str = Field(min_length=1, max_length=32)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return strip_non_blank(value, "title")

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        return strip_non_blank(value, "content")

    @field_validator("dept_code")
    @classmethod
    def validate_dept_code(cls, value: str) -> str:
        return strip_non_blank(value, "dept_code").upper()


class PostUpdateRequest(BaseRequest):
    title: str = Field(min_length=1, max_length=200)
    # WHY: 크기 상한 초과 본문이 422 대신 serialize_event_checked()의 413으로 처리되도록 max_length를 두지 않는다.
    content: str = Field(min_length=1)
    category: PostCategory
    dept_code: str | None = Field(default=None, min_length=1, max_length=32)
    version: int = Field(ge=1)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return strip_non_blank(value, "title")

    @field_validator("content")
    @classmethod
    def validate_content(cls, value: str) -> str:
        return strip_non_blank(value, "content")

    @field_validator("dept_code")
    @classmethod
    def validate_dept_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return strip_non_blank(value, "dept_code").upper()


class PostResponse(BaseResponse):
    id: UUID
    title: str
    content: str
    category: PostCategory
    dept_code: str
    department_name: str
    version: int
    deleted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PostPageResponse(PageResponse[PostResponse]):
    pass
