from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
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
from app.ops.api.core.auth import get_current_user
from app.ops.api.core.dependencies import require_not_draining

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


@router.post("/stream", dependencies=[Depends(require_not_draining)])
async def stream_chat(
    payload: ChatStreamRequest,
    user_id: Annotated[str, Depends(get_current_user)],
    service: ChatServiceDep,
) -> StreamingResponse:
    return await service.start_stream(payload, user_id=user_id)


@router.post("/resume", dependencies=[Depends(require_not_draining)])
async def resume_chat(
    payload: ChatResumeRequest,
    user_id: Annotated[str, Depends(get_current_user)],
    service: ChatServiceDep,
) -> StreamingResponse:
    return await service.resume_stream(payload, user_id=user_id)


@router.get("/threads", response_model=ChatThreadListResponse)
async def list_chat_threads(
    user_id: Annotated[str, Depends(get_current_user)],
    service: ChatServiceDep,
    limit: Annotated[int, Query(ge=1, le=MAX_THREAD_LIST_LIMIT)] = DEFAULT_THREAD_LIST_LIMIT,
) -> ChatThreadListResponse:
    return await service.list_threads(user_id=user_id, limit=limit)


@router.get("/history/{thread_id}", response_model=ChatHistoryResponse)
async def get_chat_history(
    thread_id: Annotated[str, Path(min_length=1, max_length=64)],
    user_id: Annotated[str, Depends(get_current_user)],
    service: ChatServiceDep,
) -> ChatHistoryResponse:
    return await service.get_history(thread_id, user_id=user_id)
