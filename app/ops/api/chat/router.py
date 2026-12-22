from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path
from fastapi.responses import StreamingResponse

from app.ops.api.chat.dependencies import ChatServiceDep
from app.ops.api.chat.schemas import (
    ChatHistoryResponse,
    ChatResumeRequest,
    ChatStreamRequest,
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


@router.get("/history/{thread_id}", response_model=ChatHistoryResponse)
async def get_chat_history(
    thread_id: Annotated[str, Path(min_length=1, max_length=64)],
    user_id: Annotated[str, Depends(get_current_user)],
    service: ChatServiceDep,
) -> ChatHistoryResponse:
    return await service.get_history(thread_id, user_id=user_id)
