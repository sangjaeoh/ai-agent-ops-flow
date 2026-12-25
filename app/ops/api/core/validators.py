from __future__ import annotations

import re

DOC_CODE_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}"
_DOC_CODE_RE = re.compile(DOC_CODE_PATTERN)


def reject_nul_char(value: str, field_name: str) -> str:
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain NUL characters")
    return value


def strip_non_blank(value: str, field_name: str) -> str:
    reject_nul_char(value, field_name)
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be blank")
    return stripped


def require_non_blank(value: str, field_name: str) -> str:
    reject_nul_char(value, field_name)
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


def validate_doc_code(value: str, *, strip: bool = True) -> str:
    reject_nul_char(value, "doc_code")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("doc_code must not contain control characters")
    candidate = value.strip() if strip else value
    if not candidate:
        raise ValueError("doc_code must not be blank")
    if ".." in candidate or _DOC_CODE_RE.fullmatch(candidate) is None:
        raise ValueError(
            "doc_code must start with an ASCII letter or digit and contain only ASCII letters, digits, '.', '_', or '-'"
        )
    return candidate
