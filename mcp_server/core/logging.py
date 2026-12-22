"""`mcp-server` 독립 이미지용 JSON 구조화 로깅 및 민감 정보 마스킹 모듈(`app/shared` 비의존)."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

trace_id_var: ContextVar[str | None] = ContextVar("mcp_trace_id", default=None)

REDACTED_VALUE = "[REDACTED]"
_DSN_CREDENTIAL_RE = re.compile(r"://[^:/@\s]*:[^@\s]+@")
_NON_SENSITIVE_EXACT_KEYS: frozenset[str] = frozenset({"lock_token", "token_count"})
_NON_SENSITIVE_SUFFIXES: tuple[str, ...] = ("_tokens",)
_SENSITIVE_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "x_admin_key",
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "master_key",
        "secret_key",
    }
)
_SENSITIVE_SUFFIXES: tuple[str, ...] = (
    "_token",
    "_api_key",
    "_master_key",
    "_secret",
    "_secret_key",
)

_STANDARD_RECORD_ATTRS: frozenset[str] = frozenset(
    {
        "args",
        "asctime",
        "color_message",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)

_THIRD_PARTY_LOGGERS: tuple[str, ...] = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "fastmcp",
    "mcp",
)


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _NON_SENSITIVE_EXACT_KEYS or normalized.endswith(_NON_SENSITIVE_SUFFIXES):
        return False
    return normalized in _SENSITIVE_EXACT_KEYS or normalized.endswith(_SENSITIVE_SUFFIXES)


def _redact_sensitive_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _DSN_CREDENTIAL_RE.sub(f"://{REDACTED_VALUE}@", value)
    if isinstance(value, Mapping):
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _is_sensitive_key(key):
                sanitized[key] = REDACTED_VALUE
            else:
                sanitized[key] = _redact_sensitive_value(item)
        return sanitized
    if isinstance(value, list):
        return [_redact_sensitive_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_sensitive_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return [_redact_sensitive_value(item) for item in value]
    return _DSN_CREDENTIAL_RE.sub(f"://{REDACTED_VALUE}@", str(value))


class McpJsonFormatter(logging.Formatter):
    """`app/shared/runtime/logging.py`와 동일한 스키마·마스킹 규칙을 적용하는 독립 JSON 로그 포매터."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        rendered_msg = record.getMessage()
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "service": self._service_name,
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", None) or trace_id_var.get(),
            "thread_id": getattr(record, "thread_id", None),
            "event": getattr(record, "event", None) or rendered_msg,
            "message": rendered_msg,
        }
        latency_ms = getattr(record, "latency_ms", None)
        if latency_ms is not None:
            payload["latency_ms"] = latency_ms

        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key in payload or key.startswith("_"):
                continue
            payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        redacted = _redact_sensitive_value(payload)
        return json.dumps(redacted, ensure_ascii=False, default=str)


def configure_mcp_logging(service_name: str = "mcp-server", log_level: str = "INFO") -> None:
    """stdout JSON 로깅을 설정하고 uvicorn·fastmcp·mcp 로거를 루트 로거로 전파한다."""
    level = getattr(logging, log_level.strip().upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(McpJsonFormatter(service_name=service_name))

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)

    for logger_name in _THIRD_PARTY_LOGGERS:
        third_party = logging.getLogger(logger_name)
        third_party.handlers.clear()
        third_party.propagate = True
