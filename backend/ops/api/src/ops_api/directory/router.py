from __future__ import annotations

from fastapi import APIRouter

from ops_api.core.auth import CurrentUserDep
from ops_api.core.dependencies import OpsSessionFactoryDep
from ops_api.directory.schemas import (
    CurrentUserResponse,
    DepartmentListResponse,
    UserListResponse,
)
from ops_api.directory.service import (
    get_current_user_profile,
    list_active_departments,
    list_active_users,
)

router = APIRouter(prefix="/api/v1", tags=["directory"])


@router.get("/departments", response_model=DepartmentListResponse)
async def get_departments(
    _current_user: CurrentUserDep,
    session_factory: OpsSessionFactoryDep,
) -> DepartmentListResponse:
    return await list_active_departments(session_factory)


@router.get("/users/me", response_model=CurrentUserResponse)
async def get_my_profile(
    current_user: CurrentUserDep,
    session_factory: OpsSessionFactoryDep,
) -> CurrentUserResponse:
    return await get_current_user_profile(
        session_factory,
        current_user=current_user,
    )


@router.get("/users", response_model=UserListResponse)
async def get_users(
    _current_user: CurrentUserDep,
    session_factory: OpsSessionFactoryDep,
) -> UserListResponse:
    return await list_active_users(session_factory)
