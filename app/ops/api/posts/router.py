from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.ops.api.core.auth import require_admin_key
from app.ops.api.core.dependencies import OpsSessionDep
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
    session: OpsSessionDep,
    category: Annotated[PostCategory | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[PostResponse]:
    return await list_posts(session, category=category, limit=limit)


@router.post(
    "",
    response_model=PostResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin_key)],
)
async def create_board_post(
    payload: PostCreateRequest,
    session: OpsSessionDep,
) -> PostResponse:
    return await create_post(session, payload)


@router.put(
    "/{post_id}",
    response_model=PostResponse,
    dependencies=[Depends(require_admin_key)],
)
async def update_board_post(
    post_id: int,
    payload: PostUpdateRequest,
    session: OpsSessionDep,
) -> PostResponse:
    return await update_post(session, post_id, payload)


@router.delete(
    "/{post_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin_key)],
)
async def delete_board_post(
    post_id: int,
    session: OpsSessionDep,
) -> Response:
    await delete_post(session, post_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
