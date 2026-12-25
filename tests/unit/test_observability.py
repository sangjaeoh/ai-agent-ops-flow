from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.ops.api.infra import observability as obs_module
from app.ops.api.infra.llm import LITELLM_MODEL_METADATA_KEY
from app.ops.api.infra.observability import (
    LiteLLMAwareCallbackHandler,
    ObservabilityManager,
    normalize_model_name,
)
from app.ops.common.config import OpsSettings


class TestObservabilityAdapter:
    def test_noop_mode_when_langfuse_keys_missing(self) -> None:
        obs = ObservabilityManager(OpsSettings(_env_file=None, langfuse_public_key="", langfuse_secret_key=""))
        assert obs.enabled is False
        trace_id = obs.create_trace_id()
        assert re.fullmatch(r"[0-9a-f]{32}", trace_id)
        with obs.trace_span(trace_id=trace_id, name="chat_stream", user_id="EMP-001") as cb:
            assert cb is None
        obs.flush()
        obs.shutdown()

    def test_fail_open_on_init_trace_id_span_entry_handler_and_exit_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class BrokenLangfuse:
            def __init__(self, **_kwargs: Any) -> None:
                raise ConnectionError("langfuse unreachable")

            @staticmethod
            def create_trace_id() -> str:
                raise RuntimeError("trace id helper failed")

        monkeypatch.setattr(obs_module, "Langfuse", BrokenLangfuse)
        settings = OpsSettings(
            _env_file=None,
            langfuse_public_key="pk-test",
            langfuse_secret_key="sk-test",
            langfuse_base_url="https://langfuse.invalid",
        )
        broken_obs = ObservabilityManager(settings)
        assert broken_obs.enabled is False
        tid = broken_obs.create_trace_id()
        assert re.fullmatch(r"[0-9a-f]{32}", tid)
        with broken_obs.trace_span(trace_id=tid, name="chat_stream") as cb:
            assert cb is None

        # Now test enabled client failing on span entry, handler creation, ExitStack close, flush, and shutdown
        class FlakyClient:
            def __init__(self, *, fail_enter: bool = False, fail_exit: bool = False) -> None:
                self.fail_enter = fail_enter
                self.fail_exit = fail_exit

            @contextmanager
            def start_as_current_observation(self, **_kwargs: Any) -> Any:
                if self.fail_enter:
                    raise RuntimeError("span enter boom")
                try:
                    yield object()
                finally:
                    if self.fail_exit:
                        raise RuntimeError("span close boom")

            def flush(self) -> None:
                raise OSError("flush failed")

            def shutdown(self) -> None:
                raise OSError("shutdown failed")

        obs = ObservabilityManager(OpsSettings(_env_file=None, langfuse_public_key="", langfuse_secret_key=""))
        obs._enabled = True
        obs._public_key = "pk-flaky"

        obs._client = FlakyClient(fail_enter=True)  # type: ignore[assignment]
        with obs.trace_span(trace_id="a" * 32, name="chat_stream") as cb:
            assert cb is None

        obs._client = FlakyClient(fail_exit=True)  # type: ignore[assignment]
        monkeypatch.setattr(
            obs_module, "propagate_attributes", lambda **_kw: FlakyClient().start_as_current_observation()
        )
        monkeypatch.setattr(
            obs_module,
            "LiteLLMAwareCallbackHandler",
            lambda **_kw: (_ for _ in ()).throw(RuntimeError("handler boom")),
        )
        with obs.trace_span(trace_id="b" * 32, name="chat_stream") as cb:
            assert cb is None

        obs.flush()
        obs.shutdown()

    def test_trace_span_propagates_attributes_and_normalizes_deep_copied_model_name(self) -> None:
        exporter = InMemorySpanExporter()
        client = Langfuse(public_key="pk-inmem", secret_key="sk-inmem", span_exporter=exporter)
        try:
            obs = ObservabilityManager(OpsSettings(_env_file=None, langfuse_public_key="", langfuse_secret_key=""))
            obs._client = client
            obs._public_key = "pk-inmem"
            obs._enabled = True

            assert normalize_model_name("gemini/gemini-3.5-flash-lite") == "gemini-3.5-flash-lite"
            assert normalize_model_name("openrouter/anthropic/claude-3.5-sonnet") == "claude-3.5-sonnet"
            assert normalize_model_name("  ") is None

            trace_id = obs.create_trace_id()
            raw_result = LLMResult(
                generations=[
                    [
                        ChatGeneration(
                            message=AIMessage(
                                content="ok",
                                response_metadata={
                                    "model_name": "ops-chat",
                                    LITELLM_MODEL_METADATA_KEY: "gemini/gemini-3.5-flash-lite",
                                },
                                usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
                            )
                        )
                    ]
                ],
                llm_output=None,
            )

            user_uuid = str(uuid.uuid4())
            session_uuid = str(uuid.uuid4())
            with obs.trace_span(
                trace_id=trace_id,
                user_id=user_uuid,
                session_id=session_uuid,
                name="chat_stream",
                metadata={"version": "v0.1", "user_key": "EMP-001"},
            ) as cb:
                assert isinstance(cb, LiteLLMAwareCallbackHandler)
                run_id = uuid.uuid4()
                cb.on_chat_model_start(
                    serialized={"name": "ChatOpenAI", "id": ["langchain_openai", "ChatOpenAI"]},
                    messages=[[]],
                    run_id=run_id,
                    invocation_params={"model": "ops-chat"},
                )
                cb.on_llm_end(raw_result, run_id=run_id)
                assert cb.last_resolved_model == "gemini-3.5-flash-lite"

            # Deep copy invariant: original LLMResult is never mutated in place
            assert raw_result.llm_output is None
            assert raw_result.generations[0][0].message.response_metadata["model_name"] == "ops-chat"

            obs.flush()
            spans = exporter.get_finished_spans()
            assert any(s.name == "chat_stream" for s in spans)
            assert all(format(s.context.trace_id, "032x") == trace_id for s in spans)
            root_span = next(s for s in spans if s.name == "chat_stream")
            assert root_span.attributes.get("user.id") == user_uuid
            assert root_span.attributes.get("session.id") == session_uuid
            assert any("EMP-001" in str(v) for k, v in (root_span.attributes or {}).items() if "metadata" in k.lower())
            assert any(
                (s.attributes or {}).get("langfuse.observation.model.name") == "gemini-3.5-flash-lite" for s in spans
            )
            obs.shutdown()
        finally:
            client.shutdown()
