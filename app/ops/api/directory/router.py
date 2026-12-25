from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.ops.api.core.auth import CurrentUserDep
from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.directory.schemas import (
    CurrentUserResponse,
    DepartmentListResponse,
    UserListResponse,
)
from app.ops.api.directory.service import (
    get_current_user_profile,
    list_active_departments,
    list_active_users,
)
from app.ops.common.config import OpsSettings, get_ops_settings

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
    settings: Annotated[OpsSettings, Depends(get_ops_settings)],
) -> CurrentUserResponse:
    return await get_current_user_profile(
        session_factory,
        current_user=current_user,
        is_production=settings.is_production,
    )


@router.get("/users", response_model=UserListResponse)
async def get_users(
    _current_user: CurrentUserDep,
    session_factory: OpsSessionFactoryDep,
    settings: Annotated[OpsSettings, Depends(get_ops_settings)],
) -> UserListResponse:
    return await list_active_users(
        session_factory,
        is_production=settings.is_production,
    )
