from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

CURSOR_VERSION = 1
MAX_CURSOR_LENGTH = 512
_HMAC_TAG_BYTES = 16
_SCOPE_HASH_CHARS = 16
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_MICROSECOND = timedelta(microseconds=1)
_CURSOR_KEY_DOMAIN = b"ops-flow:cursor-signing:v1"


class InvalidCursorError(Exception):
    """커서 토큰 형식이 잘못되었거나 서명·스코프가 일치하지 않을 때 발생한다."""


def derive_cursor_signing_key(*, cursor_signing_secret: str, internal_api_token: str) -> bytes:
    explicit = cursor_signing_secret.strip()
    if explicit:
        return hmac.new(explicit.encode("utf-8"), _CURSOR_KEY_DOMAIN, hashlib.sha256).digest()
    fallback = internal_api_token.strip()
    if not fallback:
        raise RuntimeError("Cursor signing key source is empty.")
    return hmac.new(fallback.encode("utf-8"), _CURSOR_KEY_DOMAIN, hashlib.sha256).digest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not segment or not segment.isascii():
        raise InvalidCursorError("Pagination cursor contains invalid characters.")
    padding = "=" * ((4 - len(segment) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(segment + padding)
    except (ValueError, TypeError) as exc:
        raise InvalidCursorError("Pagination cursor could not be decoded.") from exc
    if _b64url_encode(decoded) != segment:
        raise InvalidCursorError("Pagination cursor is not canonically encoded.")
    return decoded


def _scope_fingerprint(scope: str) -> str:
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:_SCOPE_HASH_CHARS]


def _sign_payload(payload_b64: str, signing_key: bytes) -> str:
    digest = hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64url_encode(digest[:_HMAC_TAG_BYTES])


def _contains_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def datetime_to_epoch_us(value: datetime) -> int:
    utc_dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return (utc_dt - _EPOCH_UTC) // _ONE_MICROSECOND


def epoch_us_to_datetime(epoch_us: int) -> datetime:
    try:
        return _EPOCH_UTC + timedelta(microseconds=epoch_us)
    except (OverflowError, ValueError) as exc:
        raise InvalidCursorError("Pagination cursor timestamp is out of range.") from exc


def encode_cursor(
    *,
    endpoint: str,
    scope: str,
    keys: list[int | str],
    signing_key: bytes,
) -> str:
    payload = {
        "v": CURSOR_VERSION,
        "ep": endpoint,
        "sc": _scope_fingerprint(scope),
        "k": keys,
    }
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(raw_json)
    sig_b64 = _sign_payload(payload_b64, signing_key)
    token = f"{payload_b64}.{sig_b64}"
    if len(token) > MAX_CURSOR_LENGTH:
        raise ValueError(f"Encoded cursor exceeds {MAX_CURSOR_LENGTH} characters.")
    return token


def decode_cursor(
    raw_cursor: str,
    *,
    endpoint: str,
    scope: str,
    signing_key: bytes,
) -> list[Any]:
    if not raw_cursor or len(raw_cursor) > MAX_CURSOR_LENGTH or not raw_cursor.isascii():
        raise InvalidCursorError("Pagination cursor is invalid.")
    if _contains_control_chars(raw_cursor):
        raise InvalidCursorError("Pagination cursor is invalid.")

    parts = raw_cursor.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise InvalidCursorError("Pagination cursor format is invalid.")
    payload_b64, sig_b64 = parts

    expected_sig = _sign_payload(payload_b64, signing_key)
    if not hmac.compare_digest(sig_b64, expected_sig):
        raise InvalidCursorError("Pagination cursor signature is invalid.")

    raw_bytes = _b64url_decode(payload_b64)
    try:
        decoded = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidCursorError("Pagination cursor payload is malformed.") from exc

    if not isinstance(decoded, dict):
        raise InvalidCursorError("Pagination cursor payload is malformed.")
    if decoded.get("v") != CURSOR_VERSION:
        raise InvalidCursorError("Pagination cursor version is unsupported.")
    if decoded.get("ep") != endpoint or decoded.get("sc") != _scope_fingerprint(scope):
        raise InvalidCursorError("Pagination cursor does not match the current query.")

    keys = decoded.get("k")
    if not isinstance(keys, list) or not keys:
        raise InvalidCursorError("Pagination cursor key is invalid.")
    for item in keys:
        if isinstance(item, str) and _contains_control_chars(item):
            raise InvalidCursorError("Pagination cursor key contains forbidden characters.")
    return keys


def encode_timestamp_uuid_cursor(
    *,
    endpoint: str,
    scope: str,
    ts: datetime,
    row_id: UUID,
    signing_key: bytes,
) -> str:
    return encode_cursor(
        endpoint=endpoint,
        scope=scope,
        keys=[datetime_to_epoch_us(ts), str(row_id)],
        signing_key=signing_key,
    )


def decode_timestamp_uuid_cursor(
    raw_cursor: str,
    *,
    endpoint: str,
    scope: str,
    signing_key: bytes,
) -> tuple[datetime, UUID]:
    keys = decode_cursor(raw_cursor, endpoint=endpoint, scope=scope, signing_key=signing_key)
    if len(keys) != 2:
        raise InvalidCursorError("Pagination cursor key arity is invalid.")
    raw_us, raw_uuid = keys
    if isinstance(raw_us, bool) or not isinstance(raw_us, int) or not isinstance(raw_uuid, str):
        raise InvalidCursorError("Pagination cursor key types are invalid.")
    try:
        parsed_uuid = UUID(raw_uuid)
    except ValueError as exc:
        raise InvalidCursorError("Pagination cursor identifier is invalid.") from exc
    return epoch_us_to_datetime(raw_us), parsed_uuid
