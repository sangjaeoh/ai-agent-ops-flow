from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Query, Response, status
from pydantic import AfterValidator

from app.ops.api.core.auth import OperatorUserDep
from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.core.validators import validate_doc_code
from app.ops.api.policies.schemas import PolicyCreateRequest, PolicyPageResponse, PolicyResponse
from app.ops.api.policies.service import (
    create_or_revise_policy,
    delete_policy,
    get_active_policy,
    list_active_policies,
)
from app.shared.http.schemas import PageRequest

router = APIRouter(prefix="/api/v1/policies", tags=["policies"])


def _validate_path_doc_code(value: str) -> str:
    return validate_doc_code(value, strip=False)


DocCodePath = Annotated[str, Path(min_length=1, max_length=32), AfterValidator(_validate_path_doc_code)]


@router.get("", response_model=PolicyPageResponse)
async def get_policies(
    params: Annotated[PageRequest, Query()],
    session_factory: OpsSessionFactoryDep,
) -> PolicyPageResponse:
    return await list_active_policies(session_factory, page=params.page, size=params.size)


@router.get("/{doc_code}", response_model=PolicyResponse)
async def get_policy(
    doc_code: DocCodePath,
    session_factory: OpsSessionFactoryDep,
) -> PolicyResponse:
    return await get_active_policy(session_factory, doc_code)


@router.post(
    "",
    response_model=PolicyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upsert_policy(
    payload: PolicyCreateRequest,
    response: Response,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> PolicyResponse:
    created = await create_or_revise_policy(session_factory, payload, actor=actor)
    response.headers["Location"] = f"/api/v1/policies/{created.doc_code}"
    return created


@router.delete(
    "/{doc_code}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def deactivate_policy(
    doc_code: DocCodePath,
    actor: OperatorUserDep,
    session_factory: OpsSessionFactoryDep,
) -> Response:
    await delete_policy(session_factory, doc_code, actor=actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
