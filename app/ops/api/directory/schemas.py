from __future__ import annotations

from app.ops.api.domain.identity import ActorRole
from app.shared.http.schemas import BaseResponse, ListResponse


class DepartmentItem(BaseResponse):
    dept_code: str
    name: str


class DepartmentListResponse(ListResponse[DepartmentItem]):
    pass


class UserDirectoryItem(BaseResponse):
    user_key: str
    display_name: str
    dept_code: str | None = None
    department_name: str | None = None
    has_employee_profile: bool
    actor_role: ActorRole


class CurrentUserResponse(UserDirectoryItem):
    switching_enabled: bool


class UserListResponse(ListResponse[UserDirectoryItem]):
    pass
