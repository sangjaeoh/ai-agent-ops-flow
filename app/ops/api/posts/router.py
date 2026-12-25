from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status

from app.ops.api.core.auth import OperatorUserDep
from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.posts.schemas import (
    PostCategory,
    PostCreateRequest,
    PostResponse,
    PostUpdateRequest,
)
from app.ops.api.posts.service import (
    create_post,
    delete_post,
    list_posts,
    update_post,
)

router = APIRouter(prefix="/api/v1/posts", tags=["posts"])


@router.get("", response_model=list[PostResponse])
async def get_posts(
    session_factory: OpsSessionFactoryDep,
    category: Annotated[PostCategory | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[PostResponse]:
    return await list_posts(session_factory, category=category, limit=limit)


@router.post(
    "",
    response_model=PostResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_board_post(
    payload: PostCreateRequest,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> PostResponse:
    return await create_post(session_factory, payload, actor=actor)


@router.put(
    "/{post_id}",
    response_model=PostResponse,
)
async def update_board_post(
    post_id: UUID,
    payload: PostUpdateRequest,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> PostResponse:
    return await update_post(session_factory, post_id, payload, actor=actor)


@router.delete(
    "/{post_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_board_post(
    post_id: UUID,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> Response:
    await delete_post(session_factory, post_id, actor=actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
