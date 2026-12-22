from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_openai import ChatOpenAI
from langfuse import Langfuse
from langfuse.langchain import CallbackHandler
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.ops.api.chat.agent.graph import build_ops_graph
from app.ops.api.chat.agent.state import AgentContext
from app.ops.api.infra.llm import (
    LITELLM_MODEL_METADATA_KEY,
    LLMConfigurationError,
    ModelRouter,
    _litellm_header_slot_var,
    _LiteLLMHeaderSlot,
    _on_litellm_request,
    _on_litellm_response,
)
from app.ops.api.infra.observability import (
    LiteLLMAwareCallbackHandler,
    ObservabilityManager,
    normalize_model_name,
)
from app.ops.common.config import OpsSettings
from app.shared.runtime.logging import trace_id_var
from tests.conftest import FakeStreamingChatModel


class TestLiteLLMAwareCallbackHandlerAndRouting:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("gemini/gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
            ("openai/gpt-4.1-mini", "gpt-4.1-mini"),
            ("anthropic/claude-3-7-sonnet", "claude-3-7-sonnet"),
            ("openrouter/anthropic/claude-3.5-sonnet", "claude-3.5-sonnet"),
            ("BAAI/bge-m3", "BAAI/bge-m3"),
            ("  ", None),
            (None, None),
        ],
    )
    def test_normalize_model_name_strips_known_vendor_prefixes(self, raw: str | None, expected: str | None) -> None:
        assert normalize_model_name(raw) == expected

    def test_on_llm_end_deep_copies_prefers_header_and_handles_empty_generations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen_outputs: list[dict[str, Any]] = []
        seen_ids: list[int] = []

        def fake_super_on_llm_end(_self: Any, response: LLMResult, **_kwargs: Any) -> str:
            seen_ids.append(id(response))
            seen_outputs.append(dict(response.llm_output or {}))
            return "ok"

        monkeypatch.setattr("langfuse.langchain.CallbackHandler.on_llm_end", fake_super_on_llm_end)
        handler = LiteLLMAwareCallbackHandler()

        res = LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="ok",
                            response_metadata={
                                "model_name": "ops-chat",
                                LITELLM_MODEL_METADATA_KEY: "gemini/gemini-3.5-flash-lite",
                            },
                        )
                    )
                ]
            ],
            llm_output=None,
        )
        assert handler.on_llm_end(res, run_id=uuid.uuid4()) == "ok"
        assert seen_ids[0] != id(res)
        assert res.llm_output is None
        assert res.generations[0][0].message.response_metadata["model_name"] == "ops-chat"
        assert seen_outputs[0] == {"model_name": "gemini-3.5-flash-lite"}
        assert handler.last_resolved_model == "gemini-3.5-flash-lite"

        empty_res = LLMResult(generations=[], llm_output={"model_name": "openai/gpt-4.1-mini"})
        handler.on_llm_end(empty_res, run_id=uuid.uuid4())
        assert seen_outputs[-1] == {"model_name": "gpt-4.1-mini"}

    async def test_single_ops_chat_model_router_and_header_attribution_isolation(self) -> None:
        async def mock_litellm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            alias = body["model"]
            headers: dict[str, str] = {}
            if alias == "ops-chat":
                headers["x-litellm-model-name"] = "gemini/gemini-3.5-flash-lite"
            elif alias == "ops-chat-fallback":
                headers["x-litellm-model-name"] = "gemini/gemini-3.1-flash-lite"
            else:
                headers["x-litellm-model-id"] = "9f86d081884c7d659a2feaa0c55ad015"

            if body.get("stream"):
                headers["content-type"] = "text/event-stream"
                sse = (
                    "data: "
                    + json.dumps(
                        {
                            "id": "c1",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": alias,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": f"reply:{alias}"},
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
                    + "\n\ndata: "
                    + json.dumps(
                        {
                            "id": "c1",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": alias,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                        }
                    )
                    + "\n\ndata: [DONE]\n\n"
                )
                return httpx.Response(200, headers=headers, content=sse.encode("utf-8"))

            headers["content-type"] = "application/json"
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "id": "c1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": alias,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": f"reply:{alias}"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                },
            )

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(mock_litellm_handler),
            event_hooks={"request": [_on_litellm_request], "response": [_on_litellm_response]},
        )
        settings = OpsSettings(
            _env_file=None, litellm_llm_base_url="http://mock-litellm/v1", litellm_master_key="sk-mock"
        )
        router = ModelRouter(settings, http_async_client=mock_client)
        exporter = InMemorySpanExporter()
        lf_client = Langfuse(public_key="pk-guard", secret_key="sk-guard", span_exporter=exporter)
        obs = ObservabilityManager(settings)
        obs._client, obs._public_key, obs._enabled = lf_client, "pk-guard", True

        try:
            with obs.trace_span(
                trace_id=obs.create_trace_id(), name="chat_stream", user_id="EMP-001", session_id="t-hdr"
            ) as cb:
                assert isinstance(cb, LiteLLMAwareCallbackHandler)

                # Parallel stream & ainvoke keep header attribution isolated
                async def _stream_one() -> None:
                    async for _chunk in router.get_chat_model().astream(
                        [HumanMessage(content="hi")], config={"callbacks": [cb]}
                    ):
                        pass

                await asyncio.gather(
                    _stream_one(),
                    router.get_model("ops-chat-fallback").ainvoke(
                        [HumanMessage(content="fb")], config={"callbacks": [cb]}
                    ),
                )

                # Graph invocation via single ops-chat model
                graph = build_ops_graph(router)
                async for _part in graph.astream(
                    {"messages": [HumanMessage(content="경비 규정 알려줘")]},
                    config={"callbacks": [cb]},
                    context=AgentContext(user_id="EMP-001", thread_id="t-hdr", trace_id="0" * 32),
                    stream_mode=["messages", "updates"],
                    version="v2",
                ):
                    pass

                # Sequential non-LiteLLM model and hash-only response must not inherit previous header
                no_hdr = await router.get_model("ops-no-header").ainvoke(
                    [HumanMessage(content="x")], config={"callbacks": [cb]}
                )
                assert LITELLM_MODEL_METADATA_KEY not in no_hdr.response_metadata
                non_lt = FakeStreamingChatModel(model_name="openai/gpt-4.1-mini")
                async for _chunk in non_lt.astream([HumanMessage(content="y")], config={"callbacks": [cb]}):
                    pass
                assert cb.last_resolved_model == "gpt-4.1-mini"

            obs.flush()
            gen_spans = [
                s
                for s in exporter.get_finished_spans()
                if (s.attributes or {}).get("langfuse.observation.type") == "generation"
            ]
            gen_models = [s.attributes.get("langfuse.observation.model.name") for s in gen_spans]
            assert "ops-chat" not in gen_models
            assert "gemini-3.5-flash-lite" in gen_models
            assert "gemini-3.1-flash-lite" in gen_models
        finally:
            await mock_client.aclose()
            lf_client.shutdown()


class TestChatOpenAISdkGuardsAndYamlConfig:
    async def test_model_router_contract_errors_and_pool_limits(self) -> None:
        settings = OpsSettings(
            _env_file=None, litellm_llm_base_url="http://litellm.local:4000/v1", litellm_master_key="sk-test"
        )
        router = ModelRouter(settings)
        try:
            chat = router.get_chat_model()
            assert isinstance(chat, ChatOpenAI)
            assert chat.model_name == "ops-chat"
            assert chat.max_retries == 0
            assert chat.stream_usage is True
            assert chat.require_finish_signal is True
            pool = router._get_http_client()._transport._pool  # type: ignore[union-attr]
            assert pool._max_connections == 100 and pool._max_keepalive_connections == 40
        finally:
            await router.aclose()

        with pytest.raises(LLMConfigurationError, match="LITELLM_LLM_BASE_URL"):
            ModelRouter(
                OpsSettings(_env_file=None, litellm_llm_base_url="  ", litellm_master_key="key")
            ).get_chat_model()
        with pytest.raises(LLMConfigurationError, match="LITELLM_MASTER_KEY"):
            ModelRouter(
                OpsSettings(_env_file=None, litellm_llm_base_url="http://localhost:4000/v1", litellm_master_key="")
            ).get_chat_model()

    async def test_httpx_hooks_and_sdk_signature_contracts(self) -> None:
        slot = _LiteLLMHeaderSlot(value="stale", managed=True)
        s_tok = _litellm_header_slot_var.set(slot)
        t_tok = trace_id_var.set("abcdef0123456789abcdef0123456789")
        try:
            req = httpx.Request("POST", "http://litellm:4000/v1/chat/completions")
            await _on_litellm_request(req)
            assert slot.value is None and req.headers["X-Trace-Id"] == "abcdef0123456789abcdef0123456789"
            await _on_litellm_response(httpx.Response(200, headers={"x-litellm-model-id": "hash123"}))
            assert slot.value is None
            await _on_litellm_response(
                httpx.Response(200, headers={"x-litellm-model-name": "gemini/gemini-3.5-flash-lite"})
            )
            assert slot.value == "gemini/gemini-3.5-flash-lite"
        finally:
            trace_id_var.reset(t_tok)
            _litellm_header_slot_var.reset(s_tok)

        inspect.signature(ChatOpenAI._astream).bind(object(), [], stop=None, run_manager=None, stream_usage=True)
        inspect.signature(ChatOpenAI._agenerate).bind(object(), [], stop=None, run_manager=None, extra_body={})
        inspect.signature(Langfuse.start_as_current_observation).bind(object(), name="span", as_type="span")
        inspect.signature(CallbackHandler.on_llm_end).bind(
            object(), LLMResult(generations=[]), run_id=uuid.uuid4(), parent_run_id=None
        )

    def test_litellm_config_enforces_ops_chat_fallbacks_drop_params_and_ml_zero_retry(self) -> None:
        root = Path(__file__).resolve().parents[2]
        assert not (root / "docker" / "litellm" / "litellm_config.test.yaml").exists()
        config_text = (root / "docker" / "litellm" / "litellm_config.yaml").read_text(encoding="utf-8")
        compose_text = (root / "docker-compose.yml").read_text(encoding="utf-8")
        env_text = (root / ".env.example").read_text(encoding="utf-8")
        for filename, text in (
            ("litellm_config.yaml", config_text),
            ("docker-compose.yml", compose_text),
            (".env.example", env_text),
        ):
            assert "OPENAI_API_KEY" not in text, filename
            assert "gpt-4.1-mini" not in text, filename

        cfg = yaml.safe_load(config_text)
        models_by_name = {entry["model_name"]: entry["litellm_params"] for entry in cfg["model_list"]}
        assert {"ops-chat", "ops-chat-fallback"}.issubset(models_by_name)
        for alias in ("ops-chat", "ops-chat-fallback"):
            params = models_by_name[alias]
            assert params["model"].startswith("gemini/")
            assert params["api_key"] == "os.environ/GEMINI_API_KEY"
            assert params["timeout"] > 0
        assert models_by_name["ops-chat"]["timeout"] + models_by_name["ops-chat-fallback"]["timeout"] < 45

        rs = cfg["router_settings"]
        assert {"ops-chat": ["ops-chat-fallback"]} in rs["fallbacks"]
        assert rs["retry_policy"]["TimeoutErrorRetries"] == 0
        for ml_alias in ("ops-embed", "ops-rerank"):
            assert rs["model_group_retry_policy"][ml_alias]["DefaultRetries"] == 0

        assert cfg["litellm_settings"]["cache"] is False
        assert cfg["litellm_settings"]["callbacks"] == []
        assert cfg["litellm_settings"]["drop_params"] is True
