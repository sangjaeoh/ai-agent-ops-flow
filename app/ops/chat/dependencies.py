from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from app.ops.chat.service import ChatService
from app.ops.core.dependencies import OpsRuntimeDep


def get_chat_service(runtime: OpsRuntimeDep) -> ChatService:
    """요청별 `ChatService` 인스턴스를 생성한다."""
    return ChatService(runtime)


ChatServiceDep = Annotated[ChatService, Depends(get_chat_service)]
