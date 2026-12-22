from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.ops.agent.memory import delete_user_memories, get_user_memory_items
from app.ops.auth import get_current_user
from app.ops.dependencies import OpsRuntimeDep
from app.ops.domain.schemas import MemoryProfileItem, MemoryProfileResponse
from app.ops.errors import ApiError

router = APIRouter(prefix="/api/v1/memory", tags=["memory"])


def _assert_memory_owner(requested_user_id: str, current_user: str) -> None:
    if requested_user_id != current_user:
        raise ApiError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="forbidden",
            detail=f"Cannot access long-term memory for user '{requested_user_id}'.",
        )


@router.get("", response_model=MemoryProfileResponse)
async def get_self_memory(
    runtime: OpsRuntimeDep,
    current_user: Annotated[str, Depends(get_current_user)],
) -> MemoryProfileResponse:
    raw_items = await get_user_memory_items(runtime.store, current_user)
    return MemoryProfileResponse(
        user_id=current_user,
        items=[MemoryProfileItem.model_validate(item) for item in raw_items],
    )


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_self_memory(
    runtime: OpsRuntimeDep,
    current_user: Annotated[str, Depends(get_current_user)],
) -> Response:
    await delete_user_memories(runtime.store, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{user_id}", response_model=MemoryProfileResponse)
async def get_user_memory(
    user_id: str,
    runtime: OpsRuntimeDep,
    current_user: Annotated[str, Depends(get_current_user)],
) -> MemoryProfileResponse:
    _assert_memory_owner(user_id, current_user)
    raw_items = await get_user_memory_items(runtime.store, user_id)
    return MemoryProfileResponse(
        user_id=user_id,
        items=[MemoryProfileItem.model_validate(item) for item in raw_items],
    )


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user_memory(
    user_id: str,
    runtime: OpsRuntimeDep,
    current_user: Annotated[str, Depends(get_current_user)],
) -> Response:
    _assert_memory_owner(user_id, current_user)
    await delete_user_memories(runtime.store, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
