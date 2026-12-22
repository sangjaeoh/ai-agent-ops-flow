from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Literal, cast

from langchain_core.messages import AnyMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field, create_model

from app.ops.core.metrics import MetricsRegistry
from app.ops.infra.retrieval_client import (
    RAG_SERVICE_UNAVAILABLE_SIGNAL as RAG_SERVICE_UNAVAILABLE_SIGNAL,
)
from app.ops.infra.retrieval_client import (
    RetrievalClient,
    RetrievalServiceUnavailableError,
)
from app.shared.contracts.enums import RetrievalSignal, SearchMode
from app.shared.runtime.logging import trace_id_var

logger = logging.getLogger(__name__)

SEARCH_TOOL_NAME = "search_workspace_knowledge"
EMPLOYEE_PROFILE_TOOL_NAME = "get_employee_profile"
SEND_WEBHOOK_TOOL_NAME = "send_team_webhook"

WRITE_TOOL_NAMES: frozenset[str] = frozenset({SEND_WEBHOOK_TOOL_NAME})

NO_RELEVANT_DOCUMENTS_SIGNAL = RetrievalSignal.NO_RELEVANT_DOCUMENTS.value


class _Unset(Enum):
    VALUE = auto()


_UNSET = _Unset.VALUE


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    """도구 실행 시점의 인증 사용자, 검색 모드, HITL 멱등성 키를 캡슐화하는 불변 컨텍스트."""

    user_id: str = ""
    search_mode: SearchMode = SearchMode.HYBRID_RERANK
    idempotency_key: str = ""


_DEFAULT_TOOL_CONTEXT = ToolExecutionContext()
_tool_context_var: ContextVar[ToolExecutionContext | None] = ContextVar(
    "agent_tool_context",
    default=None,
)


def get_tool_context() -> ToolExecutionContext:
    """현재 비동기 실행 컨텍스트에 바인딩된 `ToolExecutionContext`를 반환한다."""
    return _tool_context_var.get() or _DEFAULT_TOOL_CONTEXT


@contextmanager
def bind_tool_context(
    *,
    user_id: str | _Unset = _UNSET,
    search_mode: SearchMode | _Unset = _UNSET,
    idempotency_key: str | _Unset = _UNSET,
) -> Iterator[ToolExecutionContext]:
    """지정한 필드만 병합해 `ToolExecutionContext`를 바인딩하고 종료 시 안전하게 복원한다."""
    current = get_tool_context()
    next_ctx = ToolExecutionContext(
        user_id=current.user_id if isinstance(user_id, _Unset) else user_id,
        search_mode=current.search_mode if isinstance(search_mode, _Unset) else search_mode,
        idempotency_key=current.idempotency_key if isinstance(idempotency_key, _Unset) else idempotency_key,
    )
    token = _tool_context_var.set(next_ctx)
    try:
        yield next_ctx
    finally:
        with suppress(ValueError):
            _tool_context_var.reset(token)


def split_tool_calls(
    tool_calls: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """도구 호출 목록을 읽기(RAG/MCP Read)와 HITL 승인 대상 쓰기 호출로 분리한다."""
    read_calls: list[dict[str, Any]] = []
    write_calls: list[dict[str, Any]] = []
    for call in tool_calls:
        name = str(call.get("name", ""))
        if name in WRITE_TOOL_NAMES:
            write_calls.append(dict(call))
        else:
            read_calls.append(dict(call))
    return read_calls, write_calls


def has_rag_unavailable_signal(turn_messages: Sequence[AnyMessage]) -> bool:
    """현재 턴 도구 응답에 `RAG_SERVICE_UNAVAILABLE` Fail-Closed 시그널이 포함되어 있는지 확인한다."""
    for msg in turn_messages:
        if isinstance(msg, ToolMessage):
            content_text = normalize_tool_output_to_text(msg.content)
            if RAG_SERVICE_UNAVAILABLE_SIGNAL in content_text:
                return True
    return False


class _SearchKnowledgeArgs(BaseModel):
    query: str = Field(min_length=1, max_length=1000, description="검색할 사내 규정·공지 질의")
    top_k: int = Field(default=5, ge=1, le=10, description="반환할 최대 근거 청크 수 (1~10)")


class _EmployeeProfileArgs(BaseModel):
    """LLM이 `emp_code`를 넘기지 못하도록 비워 둔 스키마. 서버가 인증된 `user_id`를 주입한다."""

    model_config = ConfigDict(extra="ignore")


class _SendTeamWebhookArgs(BaseModel):
    """LLM에 노출하는 기본 Webhook 인자 스키마(`enum` 미제공 목 환경 폴백). `idempotency_key`는 서버가 주입한다."""

    model_config = ConfigDict(extra="ignore")

    channel_key: str = Field(min_length=1, description="허용된 사내 알림 채널 키")
    title: str = Field(min_length=1, max_length=100, description="알림 제목 (최대 100자)")
    message: str = Field(min_length=1, max_length=1000, description="알림 본문 (최대 1000자)")


def _extract_channel_key_enum(raw_tool: BaseTool) -> tuple[str, ...]:
    """MCP `send_team_webhook` 원본 도구 스키마에서 `channel_key.enum` 허용 목록을 추출한다."""
    raw_schema = raw_tool.args_schema
    schema_dict: dict[str, Any] | None = None
    if isinstance(raw_schema, dict):
        schema_dict = raw_schema
    elif isinstance(raw_schema, type) and issubclass(raw_schema, BaseModel):
        schema_dict = raw_schema.model_json_schema()

    if not isinstance(schema_dict, dict):
        return ()
    props = schema_dict.get("properties")
    if not isinstance(props, dict):
        return ()
    channel_prop = props.get("channel_key")
    if not isinstance(channel_prop, dict):
        return ()
    raw_enum = channel_prop.get("enum")
    if not isinstance(raw_enum, list):
        return ()

    seen: set[str] = set()
    allowed: list[str] = []
    for item in raw_enum:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                allowed.append(cleaned)
    return tuple(allowed)


def _build_send_webhook_args_schema(allowed_channels: tuple[str, ...]) -> type[BaseModel]:
    """MCP 서버가 광고한 허용 채널 목록으로 동적 `Literal` 인자 스키마를 생성한다."""
    if not allowed_channels:
        return _SendTeamWebhookArgs
    channel_literal = cast(Any, Literal)[allowed_channels]
    channels_desc = ", ".join(f"'{c}'" for c in allowed_channels)
    return create_model(
        "_DynamicSendTeamWebhookArgs",
        __config__=ConfigDict(extra="ignore"),
        channel_key=(
            channel_literal,
            Field(description=f"허용된 사내 알림 채널 키 ({channels_desc})"),
        ),
        title=(str, Field(min_length=1, max_length=100, description="알림 제목 (최대 100자)")),
        message=(str, Field(min_length=1, max_length=1000, description="알림 본문 (최대 1000자)")),
    )


def normalize_tool_output_to_text(raw: Any) -> str:
    """MCP 콘텐츠 블록, dict, list, 문자열을 UTF-8 텍스트로 정규화한다."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        if not raw:
            return "[]"
        text_parts: list[str] = []
        all_text_blocks = True
        for item in raw:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                text_parts.append(item["text"])
            elif isinstance(item, str):
                text_parts.append(item)
            else:
                all_text_blocks = False
                break
        if all_text_blocks:
            return "\n".join(text_parts)
        return json.dumps(raw, ensure_ascii=False, default=str)
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False, default=str)
    return str(raw)


_UNTRUSTED_CLOSING_TAG_RE = re.compile(r"</untrusted_", re.IGNORECASE)


def escape_untrusted_delimiter(text: str) -> str:
    """비신뢰 데이터 내부의 닫는 `</untrusted_*` 태그를 이스케이프해 XML 구분자 탈출을 차단한다."""
    return _UNTRUSTED_CLOSING_TAG_RE.sub("&lt;/untrusted_", text)


def wrap_untrusted_retrieved_data(text: str) -> str:
    safe_text = escape_untrusted_delimiter(text)
    return f"<untrusted_retrieved_data>\n{safe_text}\n</untrusted_retrieved_data>"


async def _invoke_raw_mcp_tool(raw_tool: BaseTool, args: dict[str, Any]) -> str:
    """status='error'가 ToolException으로 전파되도록 ToolCall 형식으로 하위 MCP 도구를 호출한다."""
    result = await raw_tool.ainvoke(
        {
            "name": raw_tool.name,
            "args": args,
            "id": "mcp_wrapper_call",
            "type": "tool_call",
        }
    )
    if isinstance(result, ToolMessage):
        text = normalize_tool_output_to_text(result.content)
        if getattr(result, "status", "success") == "error":
            raise ToolException(text)
        return text
    return normalize_tool_output_to_text(result)


def create_search_workspace_knowledge_tool(
    retrieval_client: RetrievalClient,
    *,
    metrics: MetricsRegistry | None = None,
) -> StructuredTool:
    """Fail-Closed `RAG_SERVICE_UNAVAILABLE` 시그널을 포함한 로컬 하이브리드 RAG 도구를 생성한다."""

    async def _search_workspace_knowledge(query: str, top_k: int = 5) -> tuple[str, dict[str, Any]]:
        mode = get_tool_context().search_mode
        try:
            response = await retrieval_client.search(
                query=query,
                top_k=top_k,
                mode=mode,
            )
        except RetrievalServiceUnavailableError as exc:
            if metrics is not None:
                metrics.rag_unavailable_total.inc()
            logger.warning(
                "RAG 검색 Fail-Closed 처리 (%s): %s",
                RAG_SERVICE_UNAVAILABLE_SIGNAL,
                exc,
                extra={
                    "event": "rag_service_unavailable",
                    "trace_id": trace_id_var.get(),
                },
            )
            return (
                (
                    f"{RAG_SERVICE_UNAVAILABLE_SIGNAL}: 사내 문서 검색 서비스에 일시적인 장애가 발생했습니다. "
                    "추가 검색을 재시도하지 말고 사용자에게 일시 장애를 안내하세요."
                ),
                {"signal": RAG_SERVICE_UNAVAILABLE_SIGNAL, "items": []},
            )

        if response.abstained or response.signal == RetrievalSignal.NO_RELEVANT_DOCUMENTS or not response.items:
            return (
                f"{NO_RELEVANT_DOCUMENTS_SIGNAL}: 질의와 관련된 사내 규정 또는 공지 문서를 찾지 못했습니다.",
                {"signal": NO_RELEVANT_DOCUMENTS_SIGNAL, "items": []},
            )

        formatted_chunks: list[str] = []
        source_items: list[dict[str, Any]] = []
        for idx, item in enumerate(response.items, start=1):
            section_suffix = f" / {item.section_title}" if item.section_title else ""
            formatted_chunks.append(
                f"[{idx}] source_id={item.source_id} | type={item.source_type} | "
                f"title={item.title}{section_suffix} | score={item.score:.4f}\n{item.content}"
            )
            source_items.append(
                {
                    "source_id": item.source_id,
                    "source_type": str(item.source_type),
                    "title": item.title,
                    "score": round(float(item.score), 4),
                }
            )

        wrapped_body = wrap_untrusted_retrieved_data("\n\n".join(formatted_chunks))
        return wrapped_body, {"signal": RetrievalSignal.OK.value, "items": source_items}

    return StructuredTool(
        name=SEARCH_TOOL_NAME,
        description=(
            "사내 규정집(POL-*) 및 공지 게시판(board_posts)을 3채널 하이브리드 RAG + 리랭커로 검색합니다. "
            "관련 문서가 없으면 NO_RELEVANT_DOCUMENTS, 검색 서비스 장애 시 RAG_SERVICE_UNAVAILABLE을 반환합니다."
        ),
        args_schema=_SearchKnowledgeArgs,
        coroutine=_search_workspace_knowledge,
        response_format="content_and_artifact",
    )


def wrap_employee_profile_tool(raw_tool: BaseTool) -> StructuredTool:
    """LLM 스키마에서 `emp_code`를 제거하고 서버 측 `user_id`를 강제하도록 MCP `get_employee_profile`을 감싼다."""

    async def _call_employee_profile(**_ignored_llm_args: Any) -> str:
        user_id = get_tool_context().user_id.strip()
        if not user_id:
            raise ToolException(
                json.dumps(
                    {
                        "error_code": "missing_user_context",
                        "message": "Authenticated user_id is missing from request context.",
                    },
                    ensure_ascii=False,
                )
            )
        text = await _invoke_raw_mcp_tool(raw_tool, {"emp_code": user_id})
        return wrap_untrusted_retrieved_data(text)

    return StructuredTool(
        name=EMPLOYEE_PROFILE_TOOL_NAME,
        description=(
            "현재 로그인한 본인 직원의 사내 운영 프로필(부서, 직책, 잔여 연차, 월 경비 한도 및 잔액)을 조회합니다. "
            "별도의 사번 인자는 받지 않으며 서버가 인증된 본인 사번으로 자동 조회합니다."
        ),
        args_schema=_EmployeeProfileArgs,
        coroutine=_call_employee_profile,
        handle_tool_error=True,
    )


def wrap_send_team_webhook_tool(raw_tool: BaseTool) -> StructuredTool:
    """서버가 결정적 SHA-256 `idempotency_key`를 주입하고 MCP 허용 채널 스키마를 계승하도록 감싼다."""
    allowed_channels = _extract_channel_key_enum(raw_tool)
    args_schema = _build_send_webhook_args_schema(allowed_channels)
    if allowed_channels:
        channels_hint = f"({', '.join(repr(c) for c in allowed_channels)})"
    else:
        channels_hint = ""

    async def _call_send_webhook(
        channel_key: str,
        title: str,
        message: str,
        **_ignored_extra: Any,
    ) -> str:
        idempotency_key = get_tool_context().idempotency_key.strip()
        if not idempotency_key:
            raise ToolException(
                json.dumps(
                    {
                        "status": "failed",
                        "error_code": "FAILED_NO_RETRY",
                        "detail": "Missing deterministic idempotency_key from HITL executor.",
                    },
                    ensure_ascii=False,
                )
            )
        return await _invoke_raw_mcp_tool(
            raw_tool,
            {
                "channel_key": channel_key,
                "title": title,
                "message": message,
                "idempotency_key": idempotency_key,
            },
        )

    return StructuredTool(
        name=SEND_WEBHOOK_TOOL_NAME,
        description=(
            f"허용된 사내 담당팀 Webhook 채널{channels_hint}에 알림을 발송합니다. "
            "호출 시 시스템이 자동으로 실행을 일시정지하고 사용자에게 승인(HITL) 화면을 표시하므로, "
            "사용자가 알림 발송을 요청했다면 텍스트로 되묻지 말고 즉시 이 도구를 호출하세요."
        ),
        args_schema=args_schema,
        coroutine=_call_send_webhook,
        handle_tool_error=True,
    )


def wrap_mcp_read_tool(raw_tool: BaseTool) -> StructuredTool:
    """일반 MCP 읽기 도구의 출력을 정규화하고 `<untrusted_retrieved_data>` 태그로 격리한다."""

    async def _call_mcp_read(**kwargs: Any) -> str:
        text = await _invoke_raw_mcp_tool(raw_tool, kwargs)
        return wrap_untrusted_retrieved_data(text)

    return StructuredTool(
        name=raw_tool.name,
        description=raw_tool.description or "",
        args_schema=raw_tool.args_schema or {"type": "object", "properties": {}},
        coroutine=_call_mcp_read,
        handle_tool_error=True,
    )


def adapt_mcp_tools(raw_tools: Sequence[BaseTool]) -> list[BaseTool]:
    """MultiServerMCPClient가 반환한 원본 MCP 도구에 서버 측 보안 래퍼를 적용한다."""
    adapted: list[BaseTool] = []
    for raw_tool in raw_tools:
        if raw_tool.name == EMPLOYEE_PROFILE_TOOL_NAME:
            adapted.append(wrap_employee_profile_tool(raw_tool))
        elif raw_tool.name == SEND_WEBHOOK_TOOL_NAME:
            adapted.append(wrap_send_team_webhook_tool(raw_tool))
        else:
            adapted.append(wrap_mcp_read_tool(raw_tool))
    return adapted
