from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Depends, Header, status

from app.knowledge.common.config import RetrievalSettings, get_retrieval_settings
from app.shared.http.errors import ApiError

_BEARER_AUTH_HEADERS: dict[str, str] = {"WWW-Authenticate": "Bearer"}


def require_internal_token(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    *,
    settings: Annotated[RetrievalSettings, Depends(get_retrieval_settings)],
) -> None:
    expected = settings.internal_api_token.strip()
    if not expected or not authorization:
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="Missing or invalid Bearer token.",
            headers=_BEARER_AUTH_HEADERS,
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(token.strip(), expected):
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="unauthorized",
            detail="Missing or invalid Bearer token.",
            headers=_BEARER_AUTH_HEADERS,
        )
