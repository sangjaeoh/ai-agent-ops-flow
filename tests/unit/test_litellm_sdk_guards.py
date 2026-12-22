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

from app.ops.agent.graph import AgentContext, RouteDecision, build_ops_graph
from app.ops.config import OpsSettings
from app.ops.llm import (
    LITELLM_MODEL_METADATA_KEY,
    LLMConfigurationError,
    ModelRouter,
    _litellm_header_slot_var,
    _LiteLLMHeaderSlot,
    _on_litellm_request,
    _on_litellm_response,
)
from app.ops.observability import (
    LiteLLMAwareCallbackHandler,
    ObservabilityManager,
    normalize_model_name,
)
from app.shared.logging import trace_id_var


class TestLiteLLMAwareCallbackHandlerGuards:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("gemini/gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
            ("gemini/gemini-2.5-flash", "gemini-2.5-flash"),
            ("openai/gpt-4.1-mini", "gpt-4.1-mini"),
            ("anthropic/claude-3-7-sonnet", "claude-3-7-sonnet"),
            ("vertex_ai/gemini-2.5-pro", "gemini-2.5-pro"),
            ("bedrock/anthropic.claude-3-5-sonnet", "anthropic.claude-3-5-sonnet"),
            ("azure/gpt-4.1", "gpt-4.1"),
            ("openrouter/anthropic/claude-3.5-sonnet", "claude-3.5-sonnet"),
            ("BAAI/bge-m3", "BAAI/bge-m3"),
            ("meta-llama/Llama-3.3-70B-Instruct", "meta-llama/Llama-3.3-70B-Instruct"),
            ("gemini-3.5-flash", "gemini-3.5-flash"),
            ("  ", None),
            (None, None),
        ],
    )
    def test_normalize_model_name_strips_known_vendor_prefixes(
        self,
        raw: str | None,
        expected: str | None,
    ) -> None:
        assert normalize_model_name(raw) == expected

    def test_on_llm_end_initializes_none_llm_output_and_injects_normalized_model_before_super(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        observed_in_super: dict[str, Any] = {}

        def fake_super_on_llm_end(
            _self: Any,
            response: LLMResult,
            *,
            run_id: uuid.UUID,
            parent_run_id: uuid.UUID | None = None,
            **_kwargs: Any,
        ) -> str:
            observed_in_super["run_id"] = run_id
            observed_in_super["parent_run_id"] = parent_run_id
            observed_in_super["llm_output"] = dict(response.llm_output or {})
            observed_in_super["gen_model_name"] = response.generations[-1][-1].message.response_metadata.get(
                "model_name"
            )
            observed_in_super["response_id"] = id(response)
            return "super-called"

        monkeypatch.setattr("langfuse.langchain.CallbackHandler.on_llm_end", fake_super_on_llm_end)

        handler = LiteLLMAwareCallbackHandler()
        llm_result = LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="ok",
                            response_metadata={"model_name": "gemini/gemini-2.5-flash"},
                        )
                    )
                ]
            ],
            llm_output=None,
        )

        run_id = uuid.uuid4()
        ret = handler.on_llm_end(llm_result, run_id=run_id)
        assert ret == "super-called"
        # Immutable response.model_copy(deep=True) contract: caller's LLMResult is never mutated in place.
        assert observed_in_super["response_id"] != id(llm_result)
        assert llm_result.llm_output is None
        assert llm_result.generations[0][0].message.response_metadata["model_name"] == "gemini/gemini-2.5-flash"
        assert observed_in_super["llm_output"] == {"model_name": "gemini-2.5-flash"}
        assert observed_in_super["gen_model_name"] == "gemini-2.5-flash"
        assert handler.last_resolved_model == "gemini-2.5-flash"

    def test_on_llm_end_prefers_authoritative_litellm_header_over_group_alias_in_body(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen_outputs: list[dict[str, Any] | None] = []
        seen_gen_models: list[str | None] = []

        def fake_super_on_llm_end(_self: Any, response: LLMResult, **_kwargs: Any) -> None:
            seen_outputs.append(dict(response.llm_output or {}))
            seen_gen_models.append(response.generations[-1][-1].message.response_metadata.get("model_name"))

        monkeypatch.setattr("langfuse.langchain.CallbackHandler.on_llm_end", fake_super_on_llm_end)

        handler = LiteLLMAwareCallbackHandler()
        # LiteLLMChatOpenAI attaches x-litellm-model-name under LITELLM_MODEL_METADATA_KEY while JSON body has alias
        llm_result = LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="ok",
                            response_metadata={
                                "model_name": "ops-fast",
                                LITELLM_MODEL_METADATA_KEY: "gemini/gemini-3.5-flash-lite",
                            },
                        )
                    )
                ]
            ],
            llm_output=None,
        )
        handler.on_llm_end(llm_result, run_id=uuid.uuid4())
        assert llm_result.llm_output is None
        assert llm_result.generations[0][0].message.response_metadata["model_name"] == "ops-fast"
        assert seen_outputs == [{"model_name": "gemini-3.5-flash-lite"}]
        assert seen_gen_models == ["gemini-3.5-flash-lite"]
        assert handler.last_resolved_model == "gemini-3.5-flash-lite"

    def test_on_llm_end_handles_empty_generations_and_llm_output_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen_outputs: list[dict[str, Any] | None] = []

        def fake_super_on_llm_end(_self: Any, response: LLMResult, **_kwargs: Any) -> None:
            seen_outputs.append(dict(response.llm_output or {}))

        monkeypatch.setattr("langfuse.langchain.CallbackHandler.on_llm_end", fake_super_on_llm_end)

        handler = LiteLLMAwareCallbackHandler()
        empty_gen_result = LLMResult(generations=[], llm_output=None)
        handler.on_llm_end(empty_gen_result, run_id=uuid.uuid4())
        assert empty_gen_result.llm_output is None
        assert seen_outputs == [{}]

        output_only_result = LLMResult(generations=[], llm_output={"model_name": "openai/gpt-4.1-mini"})
        handler.on_llm_end(output_only_result, run_id=uuid.uuid4())
        assert output_only_result.llm_output == {"model_name": "openai/gpt-4.1-mini"}
        assert seen_outputs[-1] == {"model_name": "gpt-4.1-mini"}
        assert handler.last_resolved_model == "gpt-4.1-mini"

        next_result = LLMResult(
            generations=[
                [
                    ChatGeneration(
                        message=AIMessage(
                            content="next",
                            response_metadata={"model_name": "gemini/gemini-2.5-flash"},
                        )
                    )
                ]
            ],
            llm_output=None,
        )
        handler.on_llm_end(next_result, run_id=uuid.uuid4())
        assert next_result.llm_output is None
        assert seen_outputs[-1] == {"model_name": "gemini-2.5-flash"}

    async def test_parallel_chat_openai_streams_keep_contextvar_model_attribution_isolated(self) -> None:
        async def mock_litellm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            alias = body["model"]
            if alias == "ops-fast":
                await asyncio.sleep(0.05)
                real_header = "gemini/gemini-3.5-flash-lite"
                content = "fast"
            else:
                await asyncio.sleep(0.01)
                real_header = "gemini/gemini-4-hydrogen"
                content = "main"
            sse_payload = (
                "data: "
                + json.dumps(
                    {
                        "id": f"chatcmpl-{alias}",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": alias,
                        "choices": [
                            {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}
                        ],
                    }
                )
                + "\n\n"
                + "data: "
                + json.dumps(
                    {
                        "id": f"chatcmpl-{alias}",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": alias,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
                    }
                )
                + "\n\n"
                + "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "x-litellm-model-name": real_header},
                content=sse_payload.encode("utf-8"),
            )

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(mock_litellm_handler),
            event_hooks={"request": [_on_litellm_request], "response": [_on_litellm_response]},
        )
        settings = OpsSettings(
            litellm_llm_base_url="http://mock-litellm/v1",
            litellm_master_key="sk-mock",
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        router = ModelRouter(settings, http_async_client=mock_client)
        exporter = InMemorySpanExporter()
        client = Langfuse(
            public_key="pk-parallel-guard",
            secret_key="sk-parallel-guard",
            span_exporter=exporter,
        )
        obs = ObservabilityManager(settings)
        obs._client = client
        obs._public_key = "pk-parallel-guard"
        obs._enabled = True

        try:
            cb = obs.create_callback_handler()
            assert isinstance(cb, LiteLLMAwareCallbackHandler)

            async def _stream_alias(model: ChatOpenAI, prompt: str) -> None:
                async for _chunk in model.astream([HumanMessage(content=prompt)], config={"callbacks": [cb]}):
                    pass

            with obs.trace_span(trace_id=obs.create_trace_id(), name="parallel_model_isolation"):
                await asyncio.gather(
                    _stream_alias(router.get_fast_model(), "hello fast"),
                    _stream_alias(router.get_main_model(), "hello main"),
                )

            obs.flush()
            recorded_models = {
                span.attributes.get("langfuse.observation.model.name") or span.attributes.get("gen_ai.request.model")
                for span in exporter.get_finished_spans()
            }
            assert "gemini-3.5-flash-lite" in recorded_models
            assert "gemini-4-hydrogen" in recorded_models

            # Sequential astream() in the same task followed by a non-LiteLLM model MUST NOT leak the header
            from tests.conftest import FakeStreamingChatModel

            with obs.trace_span(trace_id=obs.create_trace_id(), name="sequential_non_leak"):
                await _stream_alias(router.get_fast_model(), "call 1 via litellm")
                assert cb.last_resolved_model == "gemini-3.5-flash-lite"
                non_litellm = FakeStreamingChatModel(model_name="openai/gpt-4.1-mini")
                async for _chunk in non_litellm.astream(
                    [HumanMessage(content="call 2 direct")],
                    config={"callbacks": [cb]},
                ):
                    pass
                assert cb.last_resolved_model == "gpt-4.1-mini"
        finally:
            await mock_client.aclose()
            client.shutdown()

    def test_real_langfuse_in_memory_exporter_records_normalized_model_when_llm_output_is_none(self) -> None:
        exporter = InMemorySpanExporter()
        client = Langfuse(
            public_key="pk-model-guard-test",
            secret_key="sk-model-guard-test",
            span_exporter=exporter,
        )
        try:
            obs = ObservabilityManager(OpsSettings(langfuse_public_key="", langfuse_secret_key=""))
            obs._client = client
            obs._public_key = "pk-model-guard-test"
            obs._enabled = True

            trace_id = obs.create_trace_id()
            handler = obs.create_callback_handler()
            assert isinstance(handler, LiteLLMAwareCallbackHandler)

            run_id = uuid.uuid4()
            with obs.trace_span(trace_id=trace_id, name="sdk_model_guard_test"):
                handler.on_chat_model_start(
                    serialized={"name": "ChatOpenAI", "id": ["langchain_openai", "ChatOpenAI"]},
                    messages=[[]],
                    run_id=run_id,
                    invocation_params={"model": "ops-fast"},
                )
                handler.on_llm_end(
                    LLMResult(
                        generations=[
                            [
                                ChatGeneration(
                                    message=AIMessage(
                                        content="pong",
                                        response_metadata={"model_name": "gemini/gemini-2.5-flash"},
                                        usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
                                    )
                                )
                            ]
                        ],
                        llm_output=None,
                    ),
                    run_id=run_id,
                )

            obs.flush()
            spans = exporter.get_finished_spans()
            gen_models = [
                span.attributes.get("gen_ai.request.model") or span.attributes.get("langfuse.observation.model.name")
                for span in spans
            ]
            assert "gemini-2.5-flash" in gen_models
        finally:
            client.shutdown()


class TestChatOpenAISdkGuardsAndHttpxHooks:
    async def test_model_router_enforces_zero_retries_stream_usage_and_finish_signal(self) -> None:
        settings = OpsSettings(
            litellm_llm_base_url="http://litellm.local:4000/v1",
            litellm_master_key="sk-test-master",
            llm_fast_alias="ops-fast",
            llm_main_alias="ops-main",
        )
        router = ModelRouter(settings)
        try:
            fast = router.get_fast_model()
            main = router.get_main_model()
            fallback_test = router.get_model("ops-fast-fallback-test")

            for model, expected_alias in (
                (fast, "ops-fast"),
                (main, "ops-main"),
                (fallback_test, "ops-fast-fallback-test"),
            ):
                assert isinstance(model, ChatOpenAI)
                assert model.model_name == expected_alias
                assert model.openai_api_base == "http://litellm.local:4000/v1"
                assert model.max_retries == 0
                assert model.stream_usage is True
                assert model.require_finish_signal is True
        finally:
            await router.aclose()

    def test_model_router_raises_configuration_error_when_gateway_settings_blank(self) -> None:
        with pytest.raises(LLMConfigurationError, match="LITELLM_LLM_BASE_URL"):
            ModelRouter(OpsSettings(litellm_llm_base_url="  ", litellm_master_key="key")).get_fast_model()

        with pytest.raises(LLMConfigurationError, match="LITELLM_MASTER_KEY"):
            ModelRouter(
                OpsSettings(litellm_llm_base_url="http://localhost:4000/v1", litellm_master_key="")
            ).get_main_model()

    async def test_httpx_hooks_reset_header_var_propagate_trace_id_and_ignore_model_id_hash(self) -> None:
        # Unmanaged slot (or absent slot) must ignore response headers safely.
        unmanaged = _LiteLLMHeaderSlot(value="untouched", managed=False)
        unmanaged_token = _litellm_header_slot_var.set(unmanaged)
        try:
            await _on_litellm_response(httpx.Response(200, headers={"x-litellm-model-name": "gemini/ignored"}))
            assert unmanaged.value == "untouched"
        finally:
            _litellm_header_slot_var.reset(unmanaged_token)

        managed_slot = _LiteLLMHeaderSlot(value="stale/old-model", managed=True)
        slot_token = _litellm_header_slot_var.set(managed_slot)
        trace_token = trace_id_var.set("abcdef0123456789abcdef0123456789")
        try:
            req = httpx.Request("POST", "http://litellm:4000/v1/chat/completions")
            await _on_litellm_request(req)
            assert managed_slot.value is None
            assert req.headers["X-Trace-Id"] == "abcdef0123456789abcdef0123456789"

            # x-litellm-model-id is a hash and MUST NEVER be stored as a model name
            hash_only_resp = httpx.Response(200, headers={"x-litellm-model-id": "9f86d081884c7d659a2feaa0c55ad015"})
            await _on_litellm_response(hash_only_resp)
            assert managed_slot.value is None

            # Real model header (x-litellm-model-name emitted by LiteLLM) is captured into managed slot
            real_model_resp = httpx.Response(200, headers={"x-litellm-model-name": "gemini/gemini-3.5-flash-lite"})
            await _on_litellm_response(real_model_resp)
            assert managed_slot.value == "gemini/gemini-3.5-flash-lite"
        finally:
            trace_id_var.reset(trace_token)
            _litellm_header_slot_var.reset(slot_token)

    def test_sdk_method_signature_contracts(self) -> None:
        # 1. ChatOpenAI._astream — exact call contract used by LiteLLMChatOpenAI._astream
        astream_sig = inspect.signature(ChatOpenAI._astream)
        astream_sig.bind(object(), [], stop=None, run_manager=None, stream_usage=True)
        base_astream = getattr(ChatOpenAI.__mro__[1], "_astream", None)
        if base_astream is not None:
            inspect.signature(base_astream).bind(object(), [], stop=None, run_manager=None, stream_usage=True)

        # 2. ChatOpenAI._agenerate — exact call contract used by LiteLLMChatOpenAI._agenerate
        agenerate_sig = inspect.signature(ChatOpenAI._agenerate)
        assert {"self", "messages", "stop", "run_manager"}.issubset(agenerate_sig.parameters)
        assert any(p.kind is inspect.Parameter.VAR_KEYWORD for p in agenerate_sig.parameters.values())
        agenerate_sig.bind(object(), [], stop=None, run_manager=None, extra_body={})

        # 3. Langfuse.start_as_current_observation — exact call contract used by observe_operation
        obs_sig = inspect.signature(Langfuse.start_as_current_observation)
        assert {"name", "as_type"}.issubset(obs_sig.parameters)
        obs_sig.bind(object(), name="test_span", as_type="retriever")

        # 4. CallbackHandler.on_llm_end — exact call contract used by LiteLLMAwareCallbackHandler.on_llm_end
        cb_sig = inspect.signature(CallbackHandler.on_llm_end)
        assert {"self", "response", "run_id", "parent_run_id"}.issubset(cb_sig.parameters)
        assert any(p.kind is inspect.Parameter.VAR_KEYWORD for p in cb_sig.parameters.values())
        cb_sig.bind(
            object(),
            LLMResult(generations=[]),
            run_id=uuid.uuid4(),
            parent_run_id=None,
            tags=["ops"],
        )

    async def test_model_router_http_client_sets_explicit_connection_limits(self) -> None:
        settings = OpsSettings(
            litellm_llm_base_url="http://litellm.local:4000/v1",
            litellm_master_key="sk-test-master",
        )
        router = ModelRouter(settings)
        try:
            client = router._get_http_client()
            pool = client._transport._pool  # type: ignore[union-attr]
            assert pool._max_connections == 100
            assert pool._max_keepalive_connections == 40
        finally:
            await router.aclose()

    async def test_langgraph_and_ainvoke_structured_output_preserve_x_litellm_model_name_header(self) -> None:
        async def mock_litellm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            alias = body["model"]
            is_stream = bool(body.get("stream"))
            is_structured = "response_format" in body
            messages = body.get("messages") or []
            last_user = str(messages[-1].get("content", "")) if messages else ""

            if alias == "ops-fast":
                real_header = "gemini/gemini-3.5-flash-lite"
            elif alias == "ops-main":
                real_header = "gemini/gemini-3.1-flash-lite"
            else:
                real_header = None

            headers: dict[str, str] = {}
            if real_header:
                headers["x-litellm-model-name"] = real_header
            else:
                headers["x-litellm-model-id"] = "9f86d081884c7d659a2feaa0c55ad015"

            if is_structured:
                route = "ops_query" if "경비" in last_user else "simple"
                content = json.dumps({"route": route})
            else:
                content = f"reply:{alias}"

            if is_stream:
                headers["content-type"] = "text/event-stream"
                sse_payload = (
                    "data: "
                    + json.dumps(
                        {
                            "id": f"chatcmpl-{alias}",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": alias,
                            "choices": [
                                {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}
                            ],
                        }
                    )
                    + "\n\n"
                    + "data: "
                    + json.dumps(
                        {
                            "id": f"chatcmpl-{alias}",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": alias,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
                        }
                    )
                    + "\n\n"
                    + "data: [DONE]\n\n"
                )
                return httpx.Response(200, headers=headers, content=sse_payload.encode("utf-8"))

            headers["content-type"] = "application/json"
            json_payload = {
                "id": f"chatcmpl-{alias}",
                "object": "chat.completion",
                "created": 1,
                "model": alias,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            }
            return httpx.Response(200, headers=headers, json=json_payload)

        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(mock_litellm_handler),
            event_hooks={"request": [_on_litellm_request], "response": [_on_litellm_response]},
        )
        settings = OpsSettings(
            litellm_llm_base_url="http://mock-litellm/v1",
            litellm_master_key="sk-mock",
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        router = ModelRouter(settings, http_async_client=mock_client)
        exporter = InMemorySpanExporter()
        client = Langfuse(
            public_key="pk-agenerate-guard",
            secret_key="sk-agenerate-guard",
            span_exporter=exporter,
        )
        obs = ObservabilityManager(settings)
        obs._client = client
        obs._public_key = "pk-agenerate-guard"
        obs._enabled = True

        try:
            cb = obs.create_callback_handler()
            assert isinstance(cb, LiteLLMAwareCallbackHandler)

            with obs.trace_span(trace_id=obs.create_trace_id(), name="ainvoke_and_langgraph_attribution"):
                # 1. Direct ainvoke (runs inside BaseChatModel.agenerate child task)
                direct_msg = await router.get_fast_model().ainvoke(
                    [HumanMessage(content="direct")],
                    config={"callbacks": [cb]},
                )
                assert direct_msg.response_metadata[LITELLM_MODEL_METADATA_KEY] == "gemini/gemini-3.5-flash-lite"
                assert cb.last_resolved_model == "gemini-3.5-flash-lite"

                # 2. Direct with_structured_output.ainvoke
                decision = (
                    await router.get_fast_model()
                    .with_structured_output(RouteDecision)
                    .ainvoke(
                        [HumanMessage(content="안녕")],
                        config={"callbacks": [cb]},
                    )
                )
                assert decision.route == "simple"
                assert cb.last_resolved_model == "gemini-3.5-flash-lite"

                # 3. Full LangGraph graph.astream for both simple & ops_query routes
                graph = build_ops_graph(router)
                for prompt in ("안녕하세요", "경비 규정 알려줘"):
                    async for _part in graph.astream(
                        {"messages": [HumanMessage(content=prompt)]},
                        config={"callbacks": [cb]},
                        context=AgentContext(
                            user_id="EMP-001",
                            thread_id="t-hdr",
                            trace_id="0" * 32,
                            compression_enabled=False,
                        ),
                        stream_mode=["messages", "updates"],
                        version="v2",
                    ):
                        pass

                # 4. Parallel ainvoke calls across fast and main aliases remain isolated
                fast_par, main_par = await asyncio.gather(
                    router.get_fast_model().ainvoke([HumanMessage(content="p1")], config={"callbacks": [cb]}),
                    router.get_main_model().ainvoke([HumanMessage(content="p2")], config={"callbacks": [cb]}),
                )
                assert fast_par.response_metadata[LITELLM_MODEL_METADATA_KEY] == "gemini/gemini-3.5-flash-lite"
                assert main_par.response_metadata[LITELLM_MODEL_METADATA_KEY] == "gemini/gemini-3.1-flash-lite"

                # 5. Subsequent call with hash-only header MUST NOT inherit previous x-litellm-model-name
                no_hdr_msg = await router.get_model("ops-no-header").ainvoke(
                    [HumanMessage(content="no hdr")],
                    config={"callbacks": [cb]},
                )
                assert LITELLM_MODEL_METADATA_KEY not in no_hdr_msg.response_metadata
                assert cb.last_resolved_model == "ops-no-header"

            obs.flush()
            gen_spans = [
                span
                for span in exporter.get_finished_spans()
                if (span.attributes or {}).get("langfuse.observation.type") == "generation"
            ]
            # 1 direct + 1 structured + 2 simple graph + 2 ops_query graph + 2 parallel + 1 no-header = 9 generations
            assert len(gen_spans) == 9
            gen_models = [span.attributes.get("langfuse.observation.model.name") for span in gen_spans]
            assert "ops-fast" not in gen_models
            assert "ops-main" not in gen_models
            assert gen_models.count("gemini-3.5-flash-lite") == 6
            assert gen_models.count("gemini-3.1-flash-lite") == 2
            assert gen_models.count("ops-no-header") == 1
        finally:
            await mock_client.aclose()
            client.shutdown()

    def test_litellm_config_enforces_gemini_only_chain_and_valid_ml_zero_retry_policy(self) -> None:
        root = Path(__file__).resolve().parents[2]
        config_text = (root / "docker" / "litellm" / "litellm_config.yaml").read_text(encoding="utf-8")
        compose_text = (root / "docker-compose.yml").read_text(encoding="utf-8")
        env_example_text = (root / ".env.example").read_text(encoding="utf-8")

        for filename, text in (
            ("litellm_config.yaml", config_text),
            ("docker-compose.yml", compose_text),
            (".env.example", env_example_text),
        ):
            assert "OPENAI_API_KEY" not in text, f"{filename} must not reference OPENAI_API_KEY"
            assert "gpt-4.1-mini" not in text, f"{filename} must not reference gpt-4.1-mini"

        cfg = yaml.safe_load(config_text)
        models_by_name = {entry["model_name"]: entry["litellm_params"] for entry in cfg["model_list"]}
        for alias in ("ops-fast", "ops-fast-fallback", "ops-main", "ops-main-fallback"):
            params = models_by_name[alias]
            assert params["model"].startswith("gemini/"), f"{alias} must use a Gemini model"
            assert params["api_key"] == "os.environ/GEMINI_API_KEY"
            assert "reasoning_effort" in params
            assert params["timeout"] > 0

        # Primary + fallback worst-case timeout budget MUST remain strictly below api's 45s read timeout
        assert models_by_name["ops-fast"]["timeout"] + models_by_name["ops-fast-fallback"]["timeout"] < 45
        assert models_by_name["ops-main"]["timeout"] + models_by_name["ops-main-fallback"]["timeout"] < 45

        rs = cfg["router_settings"]
        assert rs["retry_policy"]["TimeoutErrorRetries"] == 0
        assert rs["allowed_fails_policy"]["TimeoutErrorAllowedFails"] >= 2
        for ml_alias in ("ops-embed", "ops-rerank"):
            policy = rs["model_group_retry_policy"][ml_alias]
            assert "BadGatewayErrorRetries" not in policy
            assert policy["RateLimitErrorRetries"] == 0
            assert policy["TimeoutErrorRetries"] == 0
            assert policy["InternalServerErrorRetries"] == 0
            assert policy["ServiceUnavailableErrorRetries"] == 0
            assert policy["DefaultRetries"] == 0

        assert cfg["litellm_settings"]["cache"] is False
        assert cfg["litellm_settings"]["callbacks"] == []
