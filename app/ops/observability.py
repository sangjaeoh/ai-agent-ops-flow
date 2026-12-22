from __future__ import annotations

import inspect
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from functools import wraps
from typing import Any, Literal, TypeVar, cast
from uuid import UUID

from langchain_core.outputs import LLMResult
from langfuse import Langfuse, propagate_attributes
from langfuse.langchain import CallbackHandler
from opentelemetry.sdk.trace import TracerProvider

from app.ops.config import OpsSettings
from app.ops.llm import LITELLM_MODEL_METADATA_KEY

logger = logging.getLogger(__name__)

_VENDOR_PREFIXES: tuple[str, ...] = (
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

F = TypeVar("F", bound=Callable[..., Any])
ObservationType = Literal[
    "span",
    "generation",
    "embedding",
    "agent",
    "tool",
    "chain",
    "retriever",
    "evaluator",
    "guardrail",
]
SpanLevel = Literal["DEBUG", "DEFAULT", "WARNING", "ERROR"]

_active_observability_var: ContextVar[ObservabilityManager | None] = ContextVar(
    "active_observability",
    default=None,
)


@contextmanager
def _bind_active_observability(obs: ObservabilityManager) -> Iterator[None]:
    token = _active_observability_var.set(obs)
    try:
        yield
    finally:
        with suppress(ValueError):
            _active_observability_var.reset(token)


def update_current_observation(
    *,
    name: str | None = None,
    input: Any | None = None,
    output: Any | None = None,
    metadata: dict[str, Any] | None = None,
    level: SpanLevel | None = None,
    status_message: str | None = None,
) -> None:
    """활성 Langfuse v5 관측 스팬에 구조화 속성을 덧붙이는 fail-open 헬퍼."""
    obs = _active_observability_var.get()
    if obs is None or not obs.enabled or obs.client is None:
        return
    try:
        obs.client.update_current_span(
            name=name,
            input=input,
            output=output,
            metadata=metadata,
            level=level,
            status_message=status_message,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Langfuse update_current_span 실패 (fail-open): %s", exc)


class ObservationScope:
    """`observed_span()` 내부에서 활성 스팬에 결과·오류를 안전하게 기록하는 fail-open 핸들."""

    __slots__ = ("_client", "_entered", "_started")

    def __init__(self, *, client: Langfuse | None, entered: bool) -> None:
        self._client = client
        self._entered = entered
        self._started = time.perf_counter()

    @property
    def entered(self) -> bool:
        return self._entered

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self._started) * 1000)

    def set_result(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        output: Any | None = None,
    ) -> None:
        if not self._entered or self._client is None:
            return
        try:
            self._client.update_current_span(metadata=metadata, output=output)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Langfuse span 결과 갱신 실패 (fail-open): %s", exc)

    def set_error(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        output: Any | None = None,
        status_message: str | None = None,
    ) -> None:
        if not self._entered or self._client is None:
            return
        try:
            self._client.update_current_span(
                metadata=metadata,
                output=output,
                level="ERROR",
                status_message=status_message,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Langfuse span 오류 갱신 실패 (fail-open): %s", exc)


@contextmanager
def observed_span(
    *,
    name: str,
    as_type: ObservationType = "span",
) -> Iterator[ObservationScope]:
    """공개 `start_as_current_observation()`을 단일 코어로 감싸는 fail-open 컨텍스트 매니저."""
    obs = _active_observability_var.get()
    if obs is None or not obs.enabled or obs.client is None:
        yield ObservationScope(client=None, entered=False)
        return

    client = obs.client
    cm: Any = None
    entered = False
    try:
        cm = client.start_as_current_observation(as_type=as_type, name=name)
        cm.__enter__()
        entered = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Langfuse 관측 스팬 시작 실패 (name='%s', fail-open): %s", name, exc)

    scope = ObservationScope(client=client, entered=entered)
    exc_info: tuple[Any, Any, Any] = (None, None, None)
    try:
        yield scope
    except BaseException as app_exc:
        exc_info = (type(app_exc), app_exc, app_exc.__traceback__)
        raise
    finally:
        if entered and cm is not None:
            try:
                cm.__exit__(*exc_info)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Langfuse 관측 스팬 종료 실패 (name='%s', fail-open): %s", name, exc)


def observe_operation(
    *,
    name: str,
    as_type: ObservationType = "span",
    capture_input: bool = False,
    capture_output: bool = False,
) -> Callable[[F], F]:
    """`observed_span()`에 위임하는 fail-open 관측 데코레이터."""
    del capture_input, capture_output

    def decorator(func: F) -> F:
        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                with observed_span(name=name, as_type=as_type):
                    return await func(*args, **kwargs)

            return cast(F, async_wrapper)

        @wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            with observed_span(name=name, as_type=as_type):
                return func(*args, **kwargs)

        return cast(F, sync_wrapper)

    return decorator


def normalize_model_name(raw_name: str | None) -> str | None:
    """Langfuse 비용 테이블이 실제 모델과 일치하도록 LiteLLM 라우팅 벤더 접두사를 반복 제거한다.

    `BAAI/bge-m3`, `meta-llama/...` 같은 조직명 네임스페이스는 보존하고,
    `openrouter/anthropic/claude-...` 같은 다중 프로바이더 접두사도 안전하게 정규화한다.
    """
    if not raw_name:
        return None
    cleaned = raw_name.strip()
    if not cleaned:
        return None
    while True:
        matched = False
        for prefix in _VENDOR_PREFIXES:
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
                matched = True
                break
        if not matched:
            break
    return cleaned or None


class LiteLLMAwareCallbackHandler(CallbackHandler):
    """LLMResult 깊은 복사본에 LiteLLM 실제 모델명을 반영하는 Langfuse v5 CallbackHandler."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_raw_model: str | None = None
        self.last_resolved_model: str | None = None

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> Any:
        raw_model: str | None = None
        if response.generations and response.generations[-1]:
            last_gen = response.generations[-1][-1]
            message = getattr(last_gen, "message", None)
            response_metadata = getattr(message, "response_metadata", None)
            generation_info = getattr(last_gen, "generation_info", None)
            if isinstance(response_metadata, dict):
                candidate = (
                    response_metadata.get(LITELLM_MODEL_METADATA_KEY)
                    or (
                        generation_info.get(LITELLM_MODEL_METADATA_KEY)
                        if isinstance(generation_info, dict)
                        else None
                    )
                    or response_metadata.get("model_name")
                    or response_metadata.get("model")
                )
                if isinstance(candidate, str) and candidate.strip():
                    raw_model = candidate.strip()
            elif isinstance(generation_info, dict):
                candidate = generation_info.get(LITELLM_MODEL_METADATA_KEY)
                if isinstance(candidate, str) and candidate.strip():
                    raw_model = candidate.strip()

        if not raw_model and isinstance(response.llm_output, dict):
            existing = response.llm_output.get("model_name")
            if isinstance(existing, str) and existing.strip():
                raw_model = existing.strip()

        normalized = normalize_model_name(raw_model)
        patched_response = response.model_copy(deep=True)

        if patched_response.llm_output is None:
            patched_response.llm_output = {}

        if normalized:
            patched_response.llm_output["model_name"] = normalized
            if patched_response.generations and patched_response.generations[-1]:
                copied_gen = patched_response.generations[-1][-1]
                copied_msg = getattr(copied_gen, "message", None)
                copied_meta = getattr(copied_msg, "response_metadata", None)
                if isinstance(copied_meta, dict):
                    copied_meta["model_name"] = normalized
            self.last_raw_model = raw_model
            self.last_resolved_model = normalized

        return super().on_llm_end(
            patched_response,
            run_id=run_id,
            parent_run_id=parent_run_id,
            **kwargs,
        )


class ObservabilityManager:
    """자격증명이 없거나 초기화에 실패하면 No-Op으로 동작하는 fail-open Langfuse v5 래퍼."""

    def __init__(self, settings: OpsSettings) -> None:
        self._client: Langfuse | None = None
        self._public_key: str | None = None
        self._enabled = False

        public_key = settings.langfuse_public_key.strip()
        secret_key = settings.langfuse_secret_key.strip()
        if not public_key or not secret_key:
            logger.info("Langfuse 자격증명이 설정되지 않아 fail-open No-Op 모드로 동작함")
            return

        try:
            self._client = Langfuse(
                public_key=public_key,
                secret_key=secret_key,
                base_url=settings.langfuse_base_url,
                timeout=5,
                tracer_provider=TracerProvider(shutdown_on_exit=False),
            )
            self._public_key = public_key
            self._enabled = True
            logger.info("Langfuse 관측 초기화 완료 (base_url=%s)", settings.langfuse_base_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Langfuse 클라이언트 초기화 실패; No-Op 모드로 전환: %s", exc)
            self._client = None
            self._public_key = None
            self._enabled = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def public_key(self) -> str | None:
        return self._public_key

    @property
    def client(self) -> Langfuse | None:
        return self._client

    def create_trace_id(self) -> str:
        """W3C 규격의 32자리 소문자 16진수 trace_id를 반환한다."""
        try:
            return Langfuse.create_trace_id()
        except Exception:  # noqa: BLE001
            return uuid.uuid4().hex

    def create_callback_handler(self) -> LiteLLMAwareCallbackHandler | None:
        if not self._enabled:
            return None
        try:
            if self._public_key:
                return LiteLLMAwareCallbackHandler(public_key=self._public_key)
            return LiteLLMAwareCallbackHandler()
        except Exception as exc:  # noqa: BLE001
            logger.warning("LiteLLMAwareCallbackHandler 생성 실패; 콜백 건너뜀: %s", exc)
            return None

    @contextmanager
    def trace_span(
        self,
        *,
        trace_id: str,
        name: str,
        user_id: str | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[Any]:
        if not self._enabled or self._client is None:
            yield None
            return

        stack = ExitStack()
        span = None
        try:
            span = stack.enter_context(
                self._client.start_as_current_observation(
                    as_type="span",
                    name=name,
                    trace_context={"trace_id": trace_id},
                )
            )
            stack.enter_context(
                propagate_attributes(
                    user_id=user_id,
                    session_id=session_id,
                    metadata=metadata,
                    trace_name=name,
                )
            )
            stack.enter_context(_bind_active_observability(self))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Langfuse trace_span 시작 실패 (fail-open): %s", exc)
            span = None
            with suppress(Exception):
                stack.close()

        try:
            yield span
        finally:
            try:
                stack.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Langfuse trace_span 종료 실패 (fail-open): %s", exc)

    def flush(self) -> None:
        if not self._enabled or self._client is None:
            return
        try:
            self._client.flush()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Langfuse flush 실패 (fail-open): %s", exc)

    def shutdown(self) -> None:
        """Langfuse OTel 버퍼를 플러시하고 종료 시 중복 플러시 없이 정리한다(fail-open)."""
        if not self._enabled or self._client is None:
            return
        try:
            self._client.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Langfuse shutdown 실패 (fail-open): %s", exc)
