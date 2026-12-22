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

from app.ops.common.config import OpsSettings
from app.shared.runtime.logging import inject_trace_id_header

LITELLM_MODEL_METADATA_KEY = "litellm_model_name"


@dataclass
class _LiteLLMHeaderSlot:
    value: str | None = None
    managed: bool = False


_litellm_header_slot_var: ContextVar[_LiteLLMHeaderSlot | None] = ContextVar("litellm_header_slot", default=None)

# x-litellm-model-id는 해시 값이므로 실제 모델명 보조 헤더 목록에서 제외한다.
_AUXILIARY_MODEL_HEADERS: tuple[str, ...] = (
    "x-litellm-model-name",
    "x-litellm-model",
    "x-litellm-response-model",
    "x-litellm-call-model",
)


class LLMConfigurationError(RuntimeError):
    """필수 LiteLLM 게이트웨이 설정이 비어 있을 때 발생한다."""


async def _on_litellm_request(request: httpx.Request) -> None:
    slot = _litellm_header_slot_var.get()
    if slot is not None and slot.managed:
        slot.value = None
    await inject_trace_id_header(request)


async def _on_litellm_response(response: httpx.Response) -> None:
    slot = _litellm_header_slot_var.get()
    if slot is None or not slot.managed:
        return
    for header_name in _AUXILIARY_MODEL_HEADERS:
        value = response.headers.get(header_name)
        if value and value.strip():
            slot.value = value.strip()
            return


class LiteLLMChatOpenAI(ChatOpenAI):
    """LiteLLM 응답의 실제 모델명 헤더를 반환 메시지에 기록하는 ChatOpenAI 서브클래스.

    BaseChatModel.agenerate()는 자식 태스크에서 실행돼 httpx 훅의 ContextVar 재바인딩이
    부모 on_llm_end()까지 이어지지 않으므로, 가변 슬롯으로 헤더를 받아 response_metadata에 옮긴다.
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
    def __init__(
        self,
        settings: OpsSettings,
        *,
        chat_model: Any | None = None,
        http_async_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._chat_model = chat_model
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

    def get_chat_model(self) -> Any:
        if self._chat_model is not None:
            return self._chat_model
        return self.get_model(self._settings.llm_chat_alias)

    async def aclose(self) -> None:
        if self._owns_http_client and self._http_async_client is not None:
            await self._http_async_client.aclose()
            self._http_async_client = None
