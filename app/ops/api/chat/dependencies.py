from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from app.ops.api.chat.service import ChatService
from app.ops.api.core.dependencies import OpsRuntimeDep


def get_chat_service(runtime: OpsRuntimeDep) -> ChatService:
    return ChatService(runtime)


ChatServiceDep = Annotated[ChatService, Depends(get_chat_service)]
