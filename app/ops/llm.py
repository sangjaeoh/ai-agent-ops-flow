from __future__ import annotations

from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.ops.config import OpsSettings
from app.shared.logging import inject_trace_id_header

LITELLM_MODEL_METADATA_KEY = "litellm_model_name"


@dataclass
class _LiteLLMHeaderSlot:
    """httpx 응답 훅과 LiteLLMChatOpenAI가 공유하는 요청별 헤더 슬롯."""

    value: str | None = None
    managed: bool = False


_litellm_header_slot_var: ContextVar[_LiteLLMHeaderSlot | None] = ContextVar("litellm_header_slot", default=None)

# 실제 모델명 보조 헤더 목록 (`x-litellm-model-id`는 해시 값이므로 읽지 않는다)
_AUXILIARY_MODEL_HEADERS: tuple[str, ...] = (
    "x-litellm-model-name",
    "x-litellm-model",
    "x-litellm-response-model",
    "x-litellm-call-model",
)


class LLMConfigurationError(RuntimeError):
    """필수 LiteLLM 게이트웨이 설정이 비어 있을 때 발생한다."""


async def _on_litellm_request(request: httpx.Request) -> None:
    """LLM 호출 직전 관리 중인 헤더 슬롯을 초기화하고 X-Trace-Id를 전파한다."""
    slot = _litellm_header_slot_var.get()
    if slot is not None and slot.managed:
        slot.value = None
    await inject_trace_id_header(request)


async def _on_litellm_response(response: httpx.Response) -> None:
    """LiteLLM 응답의 실제 모델명 보조 헤더를 슬롯에 기록한다(`x-litellm-model-id` 해시는 제외)."""
    slot = _litellm_header_slot_var.get()
    if slot is None or not slot.managed:
        return
    for header_name in _AUXILIARY_MODEL_HEADERS:
        value = response.headers.get(header_name)
        if value and value.strip():
            slot.value = value.strip()
            return


class LiteLLMChatOpenAI(ChatOpenAI):
    """LiteLLM 응답의 `x-litellm-model-name` 헤더를 호출별 메시지에 기록하는 ChatOpenAI 서브클래스.

    LangChain `BaseChatModel.agenerate()`는 자식 `asyncio.create_task()` 컨텍스트에서 실행되어
    httpx 훅에서 다시 바인딩한 ContextVar가 부모 태스크의 `on_llm_end()`까지 이어지지 않는다.
    `_agenerate`와 `_astream` 범위에서 가변 슬롯을 바인딩하고 반환 메시지의
    `response_metadata["litellm_model_name"]`에 헤더를 기록해 호출 간 누수 없이 모델 귀속을 보장한다.
    """

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        slot = _LiteLLMHeaderSlot(managed=True)
        slot_token = _litellm_header_slot_var.set(slot)
        try:
            result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
            captured = slot.value.strip() if isinstance(slot.value, str) and slot.value.strip() else None
            if captured:
                for generation in result.generations:
                    msg = getattr(generation, "message", None)
                    meta = getattr(msg, "response_metadata", None)
                    if isinstance(meta, dict):
                        meta[LITELLM_MODEL_METADATA_KEY] = captured
            return result
        finally:
            _litellm_header_slot_var.reset(slot_token)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        slot = _LiteLLMHeaderSlot(managed=True)
        slot_token = _litellm_header_slot_var.set(slot)
        header_attached = False
        try:
            async for chunk in super()._astream(
                messages,
                stop=stop,
                run_manager=run_manager,
                **kwargs,
            ):
                if not header_attached and isinstance(slot.value, str) and slot.value.strip():
                    msg = getattr(chunk, "message", None)
                    meta = getattr(msg, "response_metadata", None)
                    if isinstance(meta, dict):
                        meta[LITELLM_MODEL_METADATA_KEY] = slot.value.strip()
                        header_attached = True
                yield chunk
        finally:
            _litellm_header_slot_var.reset(slot_token)


class ModelRouter:
    """ChatOpenAI 논리 별칭 기반 벤더 중립 LiteLLM Proxy 모델 라우터."""

    def __init__(
        self,
        settings: OpsSettings,
        *,
        fast_model: Any | None = None,
        main_model: Any | None = None,
        http_async_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._fast_model = fast_model
        self._main_model = main_model
        self._models: dict[str, Any] = {}
        self._owns_http_client = http_async_client is None
        self._http_async_client: httpx.AsyncClient | None = http_async_client

    def _require_gateway_config(self) -> tuple[str, str]:
        base_url = self._settings.litellm_llm_base_url.strip()
        if not base_url:
            raise LLMConfigurationError("LITELLM_LLM_BASE_URL is not configured.")
        api_key = self._settings.litellm_master_key.strip()
        if not api_key:
            raise LLMConfigurationError("LITELLM_MASTER_KEY is not configured.")
        return base_url, api_key

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_async_client is None:
            read_timeout = self._settings.llm_read_timeout_sec
            self._http_async_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=3.0, read=read_timeout, write=10.0, pool=5.0),
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=40),
                event_hooks={
                    "request": [_on_litellm_request],
                    "response": [_on_litellm_response],
                },
            )
        return self._http_async_client

    def get_model(self, alias: str) -> Any:
        """지정한 LiteLLM 논리 모델 별칭에 바인딩된 캐시 ChatOpenAI 클라이언트를 반환한다."""
        if alias not in self._models:
            base_url, api_key = self._require_gateway_config()
            self._models[alias] = LiteLLMChatOpenAI(
                base_url=base_url,
                api_key=SecretStr(api_key),
                model=alias,
                max_retries=0,
                stream_usage=True,
                require_finish_signal=True,
                timeout=self._settings.llm_read_timeout_sec,
                http_async_client=self._get_http_client(),
            )
        return self._models[alias]

    def get_fast_model(self) -> Any:
        if self._fast_model is not None:
            return self._fast_model
        return self.get_model(self._settings.llm_fast_alias)

    def get_main_model(self) -> Any:
        if self._main_model is not None:
            return self._main_model
        return self.get_model(self._settings.llm_main_alias)

    async def aclose(self) -> None:
        """라우터가 소유한 공용 httpx.AsyncClient를 닫는다."""
        if self._owns_http_client and self._http_async_client is not None:
            await self._http_async_client.aclose()
            self._http_async_client = None
