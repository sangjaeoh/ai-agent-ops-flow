from __future__ import annotations

import math
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

PROBLEM_JSON_MEDIA_TYPE = "application/problem+json"
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_PAGE_NUMBER = 1000


class BaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _nul_exempt_fields: ClassVar[frozenset[str]] = frozenset()

    @field_validator("*", mode="after")
    @classmethod
    def _reject_nul_in_string_field(cls, value: Any, info: ValidationInfo) -> Any:
        field_name = info.field_name or ""
        if field_name in cls._nul_exempt_fields:
            return value
        if isinstance(value, str) and "\x00" in value:
            raise ValueError(f"{field_name} must not contain NUL characters")
        return value


class BaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)


class PageRequest(BaseRequest):
    page: int = Field(default=1, ge=1, le=MAX_PAGE_NUMBER)
    size: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)


class CursorPageRequest(BaseRequest):
    # WHY: cursor 검증 오류는 422 대신 400 invalid_cursor로 일원화한다.
    _nul_exempt_fields: ClassVar[frozenset[str]] = frozenset({"cursor"})

    limit: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
    cursor: str | None = None


class ValidationErrorItem(BaseResponse):
    field: str
    reason: str
    message: str


class ProblemDetailResponse(BaseResponse):
    type: str
    title: str
    status: int
    code: str
    detail: str
    instance: str
    trace_id: str
    errors: list[ValidationErrorItem] | None = None


class ListResponse[ItemT](BaseResponse):
    items: list[ItemT] = Field(default_factory=list)


class PageResponse[ItemT](ListResponse[ItemT]):
    page: int = Field(ge=1)
    size: int = Field(ge=1)
    total_items: int = Field(ge=0)
    total_pages: int = Field(ge=0)
    has_next: bool
    has_prev: bool


class CursorPageResponse[ItemT](ListResponse[ItemT]):
    next_cursor: str | None = None
    has_more: bool = False


def compute_page_meta(*, page: int, size: int, total_items: int) -> tuple[int, bool, bool]:
    total_pages = math.ceil(total_items / size) if total_items > 0 else 0
    has_next = page < total_pages
    has_prev = page > 1 and total_pages > 0
    return total_pages, has_next, has_prev
