from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Depends, Header, status

from app.ops.core.config import OpsSettings, get_ops_settings
from app.shared.http.errors import ApiError


def validate_auth_settings(settings: OpsSettings) -> None:
    """기동 시 `api` 서비스의 공통 경계와 운영 인증·시크릿·DSN 설정을 Fail-Closed로 검증한다."""
    settings.validate_startup()


def get_current_user(
    x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    *,
    settings: Annotated[OpsSettings, Depends(get_ops_settings)],
) -> str:
    """요청 사용자 식별 경계.

    운영 배포 시에는 이 의존성을 OIDC/JWT 검증으로 교체하거나,
    외부 클라이언트의 `X-User-Id` 헤더를 제거하고 인증된 신원을 주입하는 리버스 프록시 뒤에서만 노출해야 한다.
    """
    if x_user_id is not None:
        cleaned = x_user_id.strip()
        if cleaned:
            if len(cleaned) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
                raise ApiError(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="bad_request",
                    detail="X-User-Id must be 1..64 printable characters without control characters.",
                )
            return cleaned

    if settings.is_production:
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="X-User-Id header is required in production.",
        )

    fallback = settings.default_user_id.strip()
    if fallback:
        return fallback

    raise ApiError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code="unauthorized",
        detail="X-User-Id header is required.",
    )


def require_admin_key(
    x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
    *,
    settings: Annotated[OpsSettings, Depends(get_ops_settings)],
) -> None:
    """지식베이스 쓰기 API용 관리자 키 검증 의존성."""
    expected = settings.admin_api_key.strip()
    provided = x_admin_key.strip() if x_admin_key is not None else ""
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="Invalid or missing X-Admin-Key.",
        )
