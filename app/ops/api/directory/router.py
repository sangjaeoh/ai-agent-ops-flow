from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.ops.api.core.auth import CurrentUserDep
from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.directory.schemas import DepartmentItem, UserDirectoryResponse
from app.ops.api.directory.service import list_active_departments, list_users_directory
from app.ops.common.config import OpsSettings, get_ops_settings

router = APIRouter(prefix="/api/v1", tags=["directory"])


@router.get("/departments", response_model=list[DepartmentItem])
async def get_departments(
    _current_user: CurrentUserDep,
    session_factory: OpsSessionFactoryDep,
) -> list[DepartmentItem]:
    return await list_active_departments(session_factory)


@router.get("/users", response_model=UserDirectoryResponse)
async def get_users(
    current_user: CurrentUserDep,
    session_factory: OpsSessionFactoryDep,
    settings: Annotated[OpsSettings, Depends(get_ops_settings)],
) -> UserDirectoryResponse:
    return await list_users_directory(
        session_factory,
        current_user=current_user,
        is_production=settings.is_production,
    )
