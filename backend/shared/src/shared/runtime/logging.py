from __future__ import annotations

import functools
import json
import logging
import re
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import structlog

if TYPE_CHECKING:
    import httpx

trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
thread_id_var: ContextVar[str | None] = ContextVar("thread_id", default=None)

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

_UVICORN_LOGGER_NAMES: tuple[str, ...] = ("uvicorn", "uvicorn.error", "uvicorn.access")


def is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _NON_SENSITIVE_EXACT_KEYS or normalized.endswith(_NON_SENSITIVE_SUFFIXES):
        return False
    return normalized in _SENSITIVE_EXACT_KEYS or normalized.endswith(_SENSITIVE_SUFFIXES)


def mask_dsn_credentials(text: str) -> str:
    return _DSN_CREDENTIAL_RE.sub(f"://{REDACTED_VALUE}@", text)


def redact_sensitive_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return mask_dsn_credentials(value)
    if isinstance(value, Mapping):
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_sensitive_key(key):
                sanitized[key] = REDACTED_VALUE
            else:
                sanitized[key] = redact_sensitive_value(item)
        return sanitized
    if isinstance(value, list):
        return [redact_sensitive_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return [redact_sensitive_value(item) for item in value]
    return mask_dsn_credentials(str(value))


def _make_stdlib_extractor(service_name: str) -> structlog.typing.Processor:
    def _extract_stdlib_fields(
        _logger: Any,
        _method_name: str,
        event_dict: structlog.typing.EventDict,
    ) -> structlog.typing.EventDict:
        record: logging.LogRecord | None = event_dict.get("_record")
        if record is None:
            return event_dict

        # ProcessorFormatter가 record.getMessage() 결과를 이미 event에 넣어 둔 상태다.
        rendered_msg = str(event_dict.get("event", ""))
        explicit_event = record.__dict__.get("event")

        merged: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "service": service_name,
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", None) or trace_id_var.get(),
            "thread_id": getattr(record, "thread_id", None) or thread_id_var.get(),
            "event": explicit_event if explicit_event else rendered_msg,
            "message": rendered_msg,
        }

        latency_ms = getattr(record, "latency_ms", None)
        if latency_ms is not None:
            merged["latency_ms"] = latency_ms

        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key in merged or key.startswith("_"):
                continue
            merged[key] = value

        # ProcessorFormatter 메타데이터와 예외, 스택 정보를 유지한다.
        for meta_key in ("_record", "_from_structlog", "exc_info", "stack_info"):
            if meta_key in event_dict:
                merged[meta_key] = event_dict[meta_key]

        return merged

    return _extract_stdlib_fields


def _make_structlog_defaults_processor(service_name: str) -> structlog.typing.Processor:
    def _ensure_common_fields(
        _logger: Any,
        method_name: str,
        event_dict: structlog.typing.EventDict,
    ) -> structlog.typing.EventDict:
        if not event_dict.get("_from_structlog"):
            return event_dict

        record: logging.LogRecord | None = event_dict.get("_record")
        event_dict.setdefault("timestamp", datetime.now(tz=UTC).isoformat())
        event_dict.setdefault("level", record.levelname if record is not None else method_name.upper())
        event_dict.setdefault("service", service_name)
        event_dict.setdefault("logger", record.name if record is not None else service_name)
        event_dict.setdefault("trace_id", trace_id_var.get())
        event_dict.setdefault("thread_id", thread_id_var.get())
        event_val = str(event_dict.get("event", ""))
        event_dict.setdefault("message", event_val)
        return event_dict

    return _ensure_common_fields


def _redact_event_dict(
    _logger: Any,
    _method_name: str,
    event_dict: structlog.typing.EventDict,
) -> structlog.typing.EventDict:
    return cast(structlog.typing.EventDict, redact_sensitive_value(event_dict))


def build_log_formatter(
    service_name: str,
    *,
    log_format: str = "json",
    app_env: str = "local",
) -> structlog.stdlib.ProcessorFormatter:
    normalized_env = app_env.strip().lower()
    normalized_format = log_format.strip().lower()
    use_console = normalized_env == "local" and normalized_format == "console"

    renderer: structlog.typing.Processor = (
        structlog.dev.ConsoleRenderer()
        if use_console
        else structlog.processors.JSONRenderer(
            serializer=functools.partial(json.dumps, ensure_ascii=False, default=str),
        )
    )

    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            _make_stdlib_extractor(service_name),
        ],
        processors=[
            _make_structlog_defaults_processor(service_name),
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            _redact_event_dict,
            renderer,
        ],
    )


def configure_logging(
    service_name: str,
    log_level: str = "INFO",
    *,
    log_format: str = "json",
    app_env: str = "local",
) -> None:
    level = getattr(logging, log_level.strip().upper(), logging.INFO)
    formatter = build_log_formatter(
        service_name=service_name,
        log_format=log_format,
        app_env=app_env,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)

    for uvicorn_logger_name in _UVICORN_LOGGER_NAMES:
        uv_logger = logging.getLogger(uvicorn_logger_name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True

    structlog.configure(
        processors=[
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


async def inject_trace_id_header(request: httpx.Request) -> None:
    trace_id = (trace_id_var.get() or "").strip()
    if trace_id and "x-trace-id" not in request.headers:
        request.headers["X-Trace-Id"] = trace_id
