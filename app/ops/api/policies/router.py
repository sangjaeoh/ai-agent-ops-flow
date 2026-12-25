from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.ops.api.core.auth import OperatorUserDep
from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyResponse
from app.ops.api.policies.service import (
    create_or_revise_policy,
    delete_policy,
    list_active_policies,
)

router = APIRouter(prefix="/api/v1/policies", tags=["policies"])


@router.get("", response_model=list[PolicyResponse])
async def get_policies(session_factory: OpsSessionFactoryDep) -> list[PolicyResponse]:
    return await list_active_policies(session_factory)


@router.post(
    "",
    response_model=PolicyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upsert_policy(
    payload: PolicyCreateRequest,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> PolicyResponse:
    return await create_or_revise_policy(session_factory, payload, actor=actor)


@router.delete(
    "/{doc_code}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def deactivate_policy(
    doc_code: str,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> Response:
    await delete_policy(session_factory, doc_code, actor=actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
