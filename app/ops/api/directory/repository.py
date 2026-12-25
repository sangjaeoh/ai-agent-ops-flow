from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.ops.api.domain.identity import EmploymentStatus, UserStatus
from app.ops.api.domain.models import Department, Employee, User

logger = logging.getLogger(__name__)

# 무제한 전체 조회를 막기 위한 방어적 내부 상한
DEFAULT_DIRECTORY_LIMIT = 500


@dataclass(frozen=True, slots=True)
class DepartmentRow:
    dept_code: str
    name: str


@dataclass(frozen=True, slots=True)
class UserDirectoryRow:
    user_key: str
    display_name: str
    dept_code: str | None
    department_name: str | None
    has_employee_profile: bool
    actor_role: str


def _build_user_directory_select() -> Select[str, str, str, str, UUID, str]:
    # INVARIANT: 비직원 및 퇴사 직원 모두 has_employee_profile=False, 부서 NULL로 통일하기 위해 ACTIVE allowlist를 적용한다.
    return (
        select(
            User.user_key,
            User.display_name,
            Department.dept_code,
            Department.name.label("department_name"),
            Employee.id.label("active_employee_id"),
            User.actor_role,
        )
        .outerjoin(
            Employee,
            and_(
                Employee.id == User.employee_id,
                Employee.employment_status == EmploymentStatus.ACTIVE,
            ),
        )
        .outerjoin(Department, Department.id == Employee.department_id)
    )


def _row_to_user_directory(row: Any) -> UserDirectoryRow:
    return UserDirectoryRow(
        user_key=str(row.user_key),
        display_name=str(row.display_name),
        dept_code=str(row.dept_code) if row.dept_code is not None else None,
        department_name=str(row.department_name) if row.department_name is not None else None,
        has_employee_profile=row.active_employee_id is not None,
        actor_role=str(row.actor_role),
    )


async def fetch_active_departments(
    session: AsyncSession,
    *,
    limit: int = DEFAULT_DIRECTORY_LIMIT,
) -> list[DepartmentRow]:
    capped_limit = max(1, limit)
    rows = (
        await session.execute(
            select(Department.dept_code, Department.name)
            .where(Department.is_active.is_(True))
            .order_by(Department.dept_code.asc())
            .limit(capped_limit)
        )
    ).all()
    if len(rows) >= capped_limit:
        logger.warning(
            "활성 부서 목록 조회가 안전 상한(%d건)에 도달함",
            capped_limit,
            extra={"event": "departments_list_limit_reached", "limit": capped_limit},
        )
    return [DepartmentRow(dept_code=str(row.dept_code), name=str(row.name)) for row in rows]


async def fetch_user_directory_item(session: AsyncSession, user_id: UUID) -> UserDirectoryRow | None:
    row = (await session.execute(_build_user_directory_select().where(User.id == user_id))).one_or_none()
    if row is None:
        return None
    return _row_to_user_directory(row)


async def fetch_active_users_directory(
    session: AsyncSession,
    *,
    limit: int = DEFAULT_DIRECTORY_LIMIT,
) -> list[UserDirectoryRow]:
    capped_limit = max(1, limit)
    rows = (
        await session.execute(
            _build_user_directory_select()
            .where(User.status == UserStatus.ACTIVE)
            .order_by(User.user_key.asc())
            .limit(capped_limit)
        )
    ).all()
    if len(rows) >= capped_limit:
        logger.warning(
            "활성 사용자 목록 조회가 안전 상한(%d건)에 도달함",
            capped_limit,
            extra={"event": "users_list_limit_reached", "limit": capped_limit},
        )
    return [_row_to_user_directory(row) for row in rows]
