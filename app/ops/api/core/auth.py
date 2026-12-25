from __future__ import annotations

import logging
from typing import Annotated

from fastapi import Depends, Header, status
from sqlalchemy import select

from app.ops.api.core.dependencies import OpsSessionFactoryDep
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus, UserStatus
from app.ops.api.domain.models import Employee, User
from app.ops.common.config import OpsSettings, get_ops_settings
from app.shared.http.errors import ApiError

logger = logging.getLogger(__name__)

_WWW_AUTHENTICATE_HEADERS: dict[str, str] = {"WWW-Authenticate": 'X-User-Id realm="ops-flow"'}


def validate_auth_settings(settings: OpsSettings) -> None:
    settings.validate_startup()


def _resolve_user_key(x_user_id: str | None, settings: OpsSettings) -> str:
    if x_user_id is not None:
        # WHY: Python str.strip()은 공백·제어문자(\t, \n, \r, \x0b, \x0c, \x1c-\x1f)를 제거하므로 strip 전에 길이와 제어문자를 검사한다.
        if len(x_user_id) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in x_user_id):
            logger.warning(
                "유효하지 않은 X-User-Id 헤더 거부",
                extra={"event": "auth_user_rejected", "reason": "invalid_header"},
            )
            raise ApiError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="bad_request",
                detail="X-User-Id must be 1..64 printable characters without control characters.",
            )
        cleaned = x_user_id.strip()
        if cleaned:
            return cleaned

    if settings.is_production:
        logger.warning(
            "프로덕션 환경에서 X-User-Id 헤더 누락으로 인증 거부",
            extra={"event": "auth_user_rejected", "reason": "missing_user"},
        )
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="X-User-Id header is required in production.",
            headers=_WWW_AUTHENTICATE_HEADERS,
        )

    fallback = settings.default_user_id.strip()
    if fallback:
        return fallback

    logger.warning(
        "X-User-Id 헤더 및 기본 사용자 설정 누락으로 인증 거부",
        extra={"event": "auth_user_rejected", "reason": "missing_user"},
    )
    raise ApiError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code="unauthorized",
        detail="X-User-Id header is required.",
        headers=_WWW_AUTHENTICATE_HEADERS,
    )


async def get_current_user(
    session_factory: OpsSessionFactoryDep,
    settings: Annotated[OpsSettings, Depends(get_ops_settings)],
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
) -> CurrentUser:
    """단명 DB 세션으로 ops.users 행위자를 검증하고 커넥션을 즉시 반환한다."""
    user_key = _resolve_user_key(x_user_id, settings)

    # WHY: SSE 스트리밍 중 커넥션 풀 점유를 막기 위해 비-yield 단명 세션에서 인증 조회만 마치고 즉시 반납한다.
    async with session_factory() as session:
        row = (
            await session.execute(
                select(
                    User.id,
                    User.user_key,
                    User.display_name,
                    User.actor_role,
                    User.status,
                    User.employee_id,
                    Employee.emp_code,
                    Employee.employment_status,
                )
                .outerjoin(Employee, Employee.id == User.employee_id)
                .where(User.user_key == user_key)
            )
        ).one_or_none()

    if row is None:
        logger.warning(
            "미등록 사용자 키로 인증 거부 (user_key=%s)",
            user_key,
            extra={"event": "auth_user_rejected", "reason": "unknown_user", "user_key": user_key},
        )
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="Unknown user credentials.",
            headers=_WWW_AUTHENTICATE_HEADERS,
        )

    if row.status != UserStatus.ACTIVE:
        logger.warning(
            "비활성 사용자 계정 접근 거부 (user_id=%s, user_key=%s)",
            row.id,
            row.user_key,
            extra={
                "event": "auth_user_rejected",
                "reason": "user_inactive",
                "user_id": str(row.id),
                "user_key": str(row.user_key),
            },
        )
        raise ApiError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="user_inactive",
            detail="User account is inactive.",
        )

    return CurrentUser(
        id=row.id,
        user_key=str(row.user_key),
        display_name=str(row.display_name),
        actor_role=ActorRole(row.actor_role),
        employee_id=row.employee_id,
        emp_code=str(row.emp_code) if row.emp_code is not None else None,
        employment_status=(EmploymentStatus(row.employment_status) if row.employment_status is not None else None),
    )


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


def require_operator(user: CurrentUserDep) -> CurrentUser:
    if user.actor_role != ActorRole.OPERATOR:
        logger.warning(
            "운영자 권한 미충족 쓰기 요청 거부 (user_id=%s, user_key=%s)",
            user.id,
            user.user_key,
            extra={
                "event": "auth_user_rejected",
                "reason": "operator_required",
                "user_id": str(user.id),
                "user_key": user.user_key,
            },
        )
        raise ApiError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="operator_required",
            detail="Operator role is required for this operation.",
        )
    return user


OperatorUserDep = Annotated[CurrentUser, Depends(require_operator)]
