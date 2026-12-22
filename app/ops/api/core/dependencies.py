from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.api.core.runtime import OpsRuntime
from app.shared.http.errors import ApiError

OpsSessionFactory = async_sessionmaker[AsyncSession]


def get_ops_runtime(request: Request) -> OpsRuntime:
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
    return runtime.require_ops_session_factory()


def get_optional_ops_session_factory(runtime: OpsRuntimeDep) -> OpsSessionFactory | None:
    return runtime.ops_session_factory


async def get_ops_session(
    factory: Annotated[OpsSessionFactory, Depends(get_ops_session_factory)],
) -> AsyncIterator[AsyncSession]:
    # 트랜잭션을 자동 시작하지 않는 단명 세션 (CRUD 라우트 전용)
    async with factory() as session:
        yield session


def require_not_draining(runtime: OpsRuntimeDep) -> None:
    if runtime.is_draining:
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="server_draining",
            detail="Server is draining and not accepting new chat streams.",
            headers={"Retry-After": "5"},
        )


OpsSessionDep = Annotated[AsyncSession, Depends(get_ops_session)]
OpsSessionFactoryDep = Annotated[OpsSessionFactory, Depends(get_ops_session_factory)]
OptionalOpsSessionFactoryDep = Annotated[
    OpsSessionFactory | None,
    Depends(get_optional_ops_session_factory),
]
