from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from app.ops.api.chat.dependencies import ChatServiceDep
from app.ops.api.chat.schemas import (
    DEFAULT_THREAD_LIST_LIMIT,
    MAX_THREAD_LIST_LIMIT,
    ChatHistoryResponse,
    ChatResumeRequest,
    ChatStreamRequest,
    ChatThreadListResponse,
)
from app.ops.api.core.auth import CurrentUserDep
from app.ops.api.core.dependencies import require_not_draining

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


@router.post("/stream", dependencies=[Depends(require_not_draining)])
async def stream_chat(
    payload: ChatStreamRequest,
    user: CurrentUserDep,
    service: ChatServiceDep,
) -> StreamingResponse:
    return await service.start_stream(payload, user=user)


@router.post("/resume", dependencies=[Depends(require_not_draining)])
async def resume_chat(
    payload: ChatResumeRequest,
    user: CurrentUserDep,
    service: ChatServiceDep,
) -> StreamingResponse:
    return await service.resume_stream(payload, user=user)


@router.get("/threads", response_model=ChatThreadListResponse)
async def list_chat_threads(
    user: CurrentUserDep,
    service: ChatServiceDep,
    limit: Annotated[int, Query(ge=1, le=MAX_THREAD_LIST_LIMIT)] = DEFAULT_THREAD_LIST_LIMIT,
) -> ChatThreadListResponse:
    return await service.list_threads(user=user, limit=limit)


@router.get("/history/{thread_id}", response_model=ChatHistoryResponse)
async def get_chat_history(
    thread_id: UUID,
    user: CurrentUserDep,
    service: ChatServiceDep,
) -> ChatHistoryResponse:
    return await service.get_history(thread_id, user=user)
