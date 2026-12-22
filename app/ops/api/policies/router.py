from __future__ import annotations

from fastapi import APIRouter, Depends, Response, status

from app.ops.api.core.auth import require_admin_key
from app.ops.api.core.dependencies import OpsSessionDep
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyResponse
from app.ops.api.policies.service import (
    create_or_revise_policy,
    delete_policy,
    list_active_policies,
)

router = APIRouter(prefix="/api/v1/policies", tags=["policies"])


@router.get("", response_model=list[PolicyResponse])
async def get_policies(session: OpsSessionDep) -> list[PolicyResponse]:
    return await list_active_policies(session)


@router.post(
    "",
    response_model=PolicyResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin_key)],
)
async def upsert_policy(
    payload: PolicyCreateRequest,
    session: OpsSessionDep,
) -> PolicyResponse:
    return await create_or_revise_policy(session, payload)


@router.delete(
    "/{doc_code}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_admin_key)],
)
async def deactivate_policy(
    doc_code: str,
    session: OpsSessionDep,
) -> Response:
    await delete_policy(session, doc_code)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
