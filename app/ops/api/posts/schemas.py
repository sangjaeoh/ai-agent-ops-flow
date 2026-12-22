from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PostCategory = Literal["NOTICE", "QNA", "OPS"]


def _strip_non_blank(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be blank")
    return stripped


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
