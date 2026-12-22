from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Request, status
from psycopg_pool import AsyncConnectionPool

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


def get_knowledge_pool(runtime: RetrievalRuntimeDep) -> AsyncConnectionPool[Any]:
    return runtime.require_knowledge_pool()


KnowledgePoolDep = Annotated[AsyncConnectionPool[Any], Depends(get_knowledge_pool)]
