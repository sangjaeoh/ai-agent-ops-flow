from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.shared.http.errors import ApiError

if TYPE_CHECKING:
    from app.ops.api.core.runtime import OpsRuntime

OpsSessionFactory = async_sessionmaker[AsyncSession]


def get_ops_runtime(request: Request) -> OpsRuntime:
    # WHY: runtime -> auth -> dependencies 순환 import를 막기 위해 런타임 타입 검사 시점에 지연 import한다.
    from app.ops.api.core.runtime import OpsRuntime as RuntimeCls

    runtime = getattr(request.app.state, "runtime", None)
    if not isinstance(runtime, RuntimeCls):
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            detail="Ops runtime is not initialized.",
            headers={"Retry-After": "5"},
        )
    return runtime


if TYPE_CHECKING:
    OpsRuntimeDep = Annotated[OpsRuntime, Depends(get_ops_runtime)]
else:
    OpsRuntimeDep = Annotated[Any, Depends(get_ops_runtime)]


def get_ops_session_factory(runtime: OpsRuntimeDep) -> OpsSessionFactory:
    return runtime.require_ops_session_factory()


def get_optional_ops_session_factory(runtime: OpsRuntimeDep) -> OpsSessionFactory | None:
    return runtime.ops_session_factory


def require_not_draining(runtime: OpsRuntimeDep) -> None:
    if runtime.is_draining:
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="server_draining",
            detail="Server is draining and not accepting new chat streams.",
            headers={"Retry-After": "5"},
        )


OpsSessionFactoryDep = Annotated[OpsSessionFactory, Depends(get_ops_session_factory)]
OptionalOpsSessionFactoryDep = Annotated[
    OpsSessionFactory | None,
    Depends(get_optional_ops_session_factory),
]
