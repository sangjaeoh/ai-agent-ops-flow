from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge.api.core.runtime import RetrievalRuntime
from app.shared.http.errors import ApiError


def get_retrieval_runtime(request: Request) -> RetrievalRuntime:
    runtime = getattr(request.app.state, "runtime", None)
    if not isinstance(runtime, RetrievalRuntime):
        raise ApiError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="service_unavailable",
            detail="Retrieval runtime is not initialized.",
            headers={"Retry-After": "5"},
        )
    return runtime


RetrievalRuntimeDep = Annotated[RetrievalRuntime, Depends(get_retrieval_runtime)]


def get_knowledge_session_factory(runtime: RetrievalRuntimeDep) -> async_sessionmaker[AsyncSession]:
    return runtime.require_knowledge_session_factory()


KnowledgeSessionFactoryDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_knowledge_session_factory)]
