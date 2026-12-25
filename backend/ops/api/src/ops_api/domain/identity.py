from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class ActorRole(StrEnum):
    MEMBER = "MEMBER"
    OPERATOR = "OPERATOR"


class UserStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class EmploymentStatus(StrEnum):
    ACTIVE = "ACTIVE"
    TERMINATED = "TERMINATED"


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: UUID
    user_key: str
    display_name: str
    actor_role: ActorRole
    employee_id: UUID | None
    emp_code: str | None
    employment_status: EmploymentStatus | None


__all__ = ["ActorRole", "CurrentUser", "EmploymentStatus", "UserStatus"]
