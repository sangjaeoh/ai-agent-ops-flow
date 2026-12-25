from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status

from app.ops.api.core.auth import OperatorUserDep
from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.posts.schemas import (
    PostCreateRequest,
    PostListRequest,
    PostPageResponse,
    PostResponse,
    PostUpdateRequest,
)
from app.ops.api.posts.service import (
    create_post,
    delete_post,
    get_post,
    list_posts,
    update_post,
)

router = APIRouter(prefix="/api/v1/posts", tags=["posts"])


@router.get("", response_model=PostPageResponse)
async def get_posts(
    params: Annotated[PostListRequest, Query()],
    session_factory: OpsSessionFactoryDep,
) -> PostPageResponse:
    return await list_posts(session_factory, category=params.category, page=params.page, size=params.size)


@router.get("/{post_id}", response_model=PostResponse)
async def get_board_post(
    post_id: UUID,
    session_factory: OpsSessionFactoryDep,
) -> PostResponse:
    return await get_post(session_factory, post_id)


@router.post(
    "",
    response_model=PostResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_board_post(
    payload: PostCreateRequest,
    response: Response,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> PostResponse:
    created = await create_post(session_factory, payload, actor=actor)
    response.headers["Location"] = f"/api/v1/posts/{created.id}"
    return created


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
