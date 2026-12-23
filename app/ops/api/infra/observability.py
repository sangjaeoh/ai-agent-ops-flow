from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from typing import Any
from uuid import UUID

from langchain_core.outputs import LLMResult
from langfuse import Langfuse, propagate_attributes
from langfuse.langchain import CallbackHandler
from opentelemetry.sdk.trace import TracerProvider

from app.ops.api.infra.llm import LITELLM_MODEL_METADATA_KEY
from app.ops.common.config import OpsSettings

logger = logging.getLogger(__name__)
_VENDOR_PREFIXES = (
    "gemini/",
    "openai/",
    "anthropic/",
    "vertex_ai/",
    "bedrock/",
    "azure/",
    "groq/",
    "cohere/",
    "openrouter/",
)


def normalize_model_name(raw_name: str | None) -> str | None:
    cleaned = raw_name.strip() if raw_name else ""
    while cleaned:
        matched = next((p for p in _VENDOR_PREFIXES if cleaned.startswith(p)), None)
        if matched is None:
            return cleaned
        cleaned = cleaned[len(matched) :]
    return None


class LiteLLMAwareCallbackHandler(CallbackHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_raw_model: str | None = None
        self.last_resolved_model: str | None = None

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, parent_run_id: UUID | None = None, **kwargs: Any) -> Any:
        last_gen = response.generations[-1][-1] if response.generations and response.generations[-1] else None
        msg_meta = getattr(getattr(last_gen, "message", None), "response_metadata", None)
        gen_info = getattr(last_gen, "generation_info", None)
        llm_out = response.llm_output if isinstance(response.llm_output, dict) else {}
        candidates = (
            msg_meta.get(LITELLM_MODEL_METADATA_KEY) if isinstance(msg_meta, dict) else None,
            gen_info.get(LITELLM_MODEL_METADATA_KEY) if isinstance(gen_info, dict) else None,
            msg_meta.get("model_name") if isinstance(msg_meta, dict) else None,
            msg_meta.get("model") if isinstance(msg_meta, dict) else None,
            llm_out.get("model_name"),
        )
        raw_model = next((c.strip() for c in candidates if isinstance(c, str) and c.strip()), None)
        normalized = normalize_model_name(raw_model)
        # 원본 LLMResult를 오염시키지 않기 위해 깊은 복사본에 실제 모델명을 기록한다.
        patched = response.model_copy(deep=True)
        if patched.llm_output is None:
            patched.llm_output = {}
        if normalized:
            patched.llm_output["model_name"] = normalized
            if patched.generations and patched.generations[-1]:
                copied_meta = getattr(getattr(patched.generations[-1][-1], "message", None), "response_metadata", None)
                if isinstance(copied_meta, dict):
                    copied_meta["model_name"] = normalized
            self.last_raw_model, self.last_resolved_model = raw_model, normalized
        return super().on_llm_end(patched, run_id=run_id, parent_run_id=parent_run_id, **kwargs)


class ObservabilityManager:
    def __init__(self, settings: OpsSettings) -> None:
        self._client: Langfuse | None = None
        self._public_key: str | None = None
        self._enabled = False
        pk, sk = settings.langfuse_public_key.strip(), settings.langfuse_secret_key.strip()
        if not pk or not sk:
            return
        try:
            self._client = Langfuse(
                public_key=pk,
                secret_key=sk,
                base_url=settings.langfuse_base_url,
                timeout=5,
                tracer_provider=TracerProvider(shutdown_on_exit=False),
            )
            self._public_key, self._enabled = pk, True
        except Exception as exc:  # noqa: BLE001 - Langfuse SDK 장애 fail-open 격리
            logger.warning(
                "Langfuse 클라이언트 초기화 실패; No-Op 모드로 전환: %s",
                exc,
                extra={"event": "langfuse_init_failed"},
            )

    @property
    def enabled(self) -> bool:
        return self._enabled

    def create_trace_id(self) -> str:
        try:
            return Langfuse.create_trace_id()
        except Exception:  # noqa: BLE001 - Langfuse SDK 장애 fail-open 격리
            return uuid.uuid4().hex

    @contextmanager
    def trace_span(
        self,
        *,
        trace_id: str,
        user_id: str | None = None,
        session_id: str | None = None,
        name: str = "chat_stream",
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[LiteLLMAwareCallbackHandler | None]:
        if not self._enabled or self._client is None:
            yield None
            return
        stack, callback, entered = ExitStack(), None, False
        try:
            stack.enter_context(
                self._client.start_as_current_observation(
                    as_type="span", name=name, trace_context={"trace_id": trace_id}
                )
            )
            stack.enter_context(
                propagate_attributes(user_id=user_id, session_id=session_id, metadata=metadata, trace_name=name)
            )
            entered = True
        except Exception as exc:  # noqa: BLE001 - Langfuse SDK 장애 fail-open 격리
            logger.warning(
                "Langfuse trace_span 시작 실패 (fail-open): %s",
                exc,
                extra={"event": "langfuse_trace_span_start_failed"},
            )
            with suppress(Exception):
                stack.close()
        if entered:
            try:
                callback = (
                    LiteLLMAwareCallbackHandler(public_key=self._public_key)
                    if self._public_key
                    else LiteLLMAwareCallbackHandler()
                )
            except Exception as exc:  # noqa: BLE001 - Langfuse SDK 장애 fail-open 격리
                logger.warning(
                    "LiteLLMAwareCallbackHandler 생성 실패 (fail-open): %s",
                    exc,
                    extra={"event": "langfuse_callback_init_failed"},
                )
        try:
            yield callback
        finally:
            try:
                stack.close()
            except Exception as exc:  # noqa: BLE001 - Langfuse SDK 장애 fail-open 격리
                logger.warning(
                    "Langfuse trace_span 종료 실패 (fail-open): %s",
                    exc,
                    extra={"event": "langfuse_trace_span_close_failed"},
                )

    def _call_client(self, method: str) -> None:
        if self._enabled and self._client is not None:
            try:
                getattr(self._client, method)()
            except Exception as exc:  # noqa: BLE001 - Langfuse SDK 장애 fail-open 격리
                logger.warning(
                    "Langfuse %s 실패 (fail-open): %s",
                    method,
                    exc,
                    extra={"event": "langfuse_client_call_failed", "method": method},
                )

    def flush(self) -> None:
        self._call_client("flush")

    def shutdown(self) -> None:
        self._call_client("shutdown")
