from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from app.ops.api.domain.identity import ActorRole


class DepartmentItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    dept_code: str
    name: str


class UserDirectoryItem(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=True)

    user_key: str
    display_name: str
    dept_code: str | None = None
    department_name: str | None = None
    has_employee_profile: bool
    actor_role: ActorRole


class UserDirectoryResponse(BaseModel):
    current_user: UserDirectoryItem
    switching_enabled: bool
    items: list[UserDirectoryItem]
