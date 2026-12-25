from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.core.errors import RepositoryNotFoundError
from app.ops.api.directory.repository import (
    UserDirectoryRow,
    fetch_active_departments,
    fetch_active_users_directory,
    fetch_user_directory_item,
)
from app.ops.api.directory.schemas import (
    CurrentUserResponse,
    DepartmentItem,
    DepartmentListResponse,
    UserDirectoryItem,
    UserListResponse,
)
from app.ops.api.domain.identity import ActorRole, CurrentUser


def _to_user_item(row: UserDirectoryRow) -> UserDirectoryItem:
    return UserDirectoryItem(
        user_key=row.user_key,
        display_name=row.display_name,
        dept_code=row.dept_code,
        department_name=row.department_name,
        has_employee_profile=row.has_employee_profile,
        actor_role=ActorRole(row.actor_role),
    )


async def list_active_departments(
    session_factory: async_sessionmaker[AsyncSession],
) -> DepartmentListResponse:
    async with session_factory() as session:
        rows = await fetch_active_departments(session)
    return DepartmentListResponse(items=[DepartmentItem(dept_code=row.dept_code, name=row.name) for row in rows])


async def get_current_user_profile(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    current_user: CurrentUser,
    is_production: bool,
) -> CurrentUserResponse:
    async with session_factory() as session:
        current_row = await fetch_user_directory_item(session, current_user.id)
    if current_row is None:
        raise RepositoryNotFoundError(f"Current user '{current_user.user_key}' not found.")

    return CurrentUserResponse(
        user_key=current_row.user_key,
        display_name=current_row.display_name,
        dept_code=current_row.dept_code,
        department_name=current_row.department_name,
        has_employee_profile=current_row.has_employee_profile,
        actor_role=ActorRole(current_row.actor_role),
        switching_enabled=not is_production,
    )


async def list_active_users(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    is_production: bool,
) -> UserListResponse:
    if is_production:
        return UserListResponse(items=[])
    async with session_factory() as session:
        rows = await fetch_active_users_directory(session)
    return UserListResponse(items=[_to_user_item(row) for row in rows])
