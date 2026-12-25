from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from app.ops.api.chat.dependencies import ChatServiceDep
from app.ops.api.chat.schemas import (
    ChatHistoryCursorRequest,
    ChatHistoryResponse,
    ChatResumeRequest,
    ChatStreamRequest,
    ChatThreadListResponse,
)
from app.ops.api.core.auth import CurrentUserDep
from app.ops.api.core.dependencies import require_not_draining
from app.shared.http.schemas import CursorPageRequest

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
    params: Annotated[CursorPageRequest, Query()],
    user: CurrentUserDep,
    service: ChatServiceDep,
) -> ChatThreadListResponse:
    return await service.list_threads(user=user, limit=params.limit, cursor=params.cursor)


@router.get("/history/{thread_id}", response_model=ChatHistoryResponse)
async def get_chat_history(
    thread_id: UUID,
    params: Annotated[ChatHistoryCursorRequest, Query()],
    user: CurrentUserDep,
    service: ChatServiceDep,
) -> ChatHistoryResponse:
    return await service.get_history(thread_id, user=user, limit=params.limit, cursor=params.cursor)
