from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from ops_api.chat.service import ChatService
from ops_api.core.dependencies import OpsRuntimeDep


def get_chat_service(runtime: OpsRuntimeDep) -> ChatService:
    return ChatService(runtime)


ChatServiceDep = Annotated[ChatService, Depends(get_chat_service)]
