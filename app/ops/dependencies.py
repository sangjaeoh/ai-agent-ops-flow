from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.chat.service import ChatService
from app.ops.errors import ApiError
from app.ops.runtime import OpsRuntime

OpsSessionFactory = async_sessionmaker[AsyncSession]


def get_ops_runtime(request: Request) -> OpsRuntime:
    """`request.app.state.runtime`에서 영속 `OpsRuntime` 컨테이너를 조회한다."""
    runtime = getattr(request.app.state, "runtime", None)
    if not isinstance(runtime, OpsRuntime):
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            detail="Ops runtime is not initialized.",
            headers={"Retry-After": "5"},
        )
    return runtime


OpsRuntimeDep = Annotated[OpsRuntime, Depends(get_ops_runtime)]


def get_ops_session_factory(runtime: OpsRuntimeDep) -> OpsSessionFactory:
    """`OpsRuntime`에서 활성 `ops` AsyncSession 팩토리를 동적으로 조회한다."""
    return runtime.require_ops_session_factory()


def get_optional_ops_session_factory(runtime: OpsRuntimeDep) -> OpsSessionFactory | None:
    """`ops` AsyncSession 팩토리를 반환하고, 단위 테스트 무DB 모드에서는 None을 반환한다."""
    return runtime.ops_session_factory


async def get_ops_session(
    factory: Annotated[OpsSessionFactory, Depends(get_ops_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """트랜잭션을 자동 시작하지 않는 단명 `AsyncSession`을 제공한다(CRUD 라우트 전용)."""
    async with factory() as session:
        yield session


def require_not_draining(runtime: OpsRuntimeDep) -> None:
    """서버가 드레이닝 중이면 새 채팅 스트림 요청을 503으로 거부한다."""
    if runtime.is_draining:
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="server_draining",
            detail="Server is draining and not accepting new chat streams.",
            headers={"Retry-After": "5"},
        )


def get_chat_service(runtime: OpsRuntimeDep) -> ChatService:
    """요청별 `ChatService` 인스턴스를 생성한다."""
    return ChatService(runtime)


OpsSessionDep = Annotated[AsyncSession, Depends(get_ops_session)]
OpsSessionFactoryDep = Annotated[OpsSessionFactory, Depends(get_ops_session_factory)]
OptionalOpsSessionFactoryDep = Annotated[
    OpsSessionFactory | None,
    Depends(get_optional_ops_session_factory),
]
ChatServiceDep = Annotated[ChatService, Depends(get_chat_service)]
