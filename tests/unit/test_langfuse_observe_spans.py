from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.tools import StructuredTool
from langfuse import Langfuse
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from mcp.types import CallToolResult, TextContent
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel

from app.ops.agent.graph import build_ops_graph
from app.ops.agent.state import AgentContext
from app.ops.agent.tools import (
    create_search_workspace_knowledge_tool,
    wrap_send_team_webhook_tool,
)
from app.ops.config import OpsSettings
from app.ops.llm import ModelRouter, _on_litellm_request, _on_litellm_response
from app.ops.main import create_app
from app.ops.mcp_client import mcp_transport_error_interceptor
from app.ops.observability import (
    LiteLLMAwareCallbackHandler,
    ObservabilityManager,
    observe_operation,
    observed_span,
    update_current_observation,
)
from app.ops.retrieval_client import (
    RetrievalClient,
    RetrievalServiceUnavailableError,
)
from app.shared.enums import RetrievalSignal, SearchMode, SourceType
from app.shared.retrieval_contracts import SearchItem, SearchResponse
from tests.conftest import FakeStreamingChatModel
from tests.helpers import ScriptedChatModel, parse_sse_events


class TestLangfuseObserveSpansAndFailOpen:
    async def test_single_trace_id_connects_root_observe_spans_and_real_model_generations(self) -> None:
        call_idx = 0

        async def mock_litellm_handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_idx
            call_idx += 1
            body = json.loads(request.content.decode("utf-8"))
            alias = body["model"]
            is_structured = "response_format" in body

            headers = {
                "content-type": "application/json",
                "x-litellm-model-name": (
                    "gemini/gemini-3.5-flash-lite" if alias == "ops-fast" else "gemini/gemini-3.1-flash-lite"
                ),
            }

            if is_structured:
                payload_msg: dict[str, Any] = {"role": "assistant", "content": json.dumps({"route": "ops_query"})}
            elif call_idx == 2:
                # 1st reasoner turn: request RAG + MCP read + MCP write
                payload_msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "tc_rag_obs",
                            "type": "function",
                            "function": {
                                "name": "search_workspace_knowledge",
                                "arguments": json.dumps({"query": "경비 규정 제4조 2항", "top_k": 5}),
                            },
                        },
                        {
                            "id": "tc_read_obs",
                            "type": "function",
                            "function": {
                                "name": "get_board_stats",
                                "arguments": json.dumps({"days": 30}),
                            },
                        },
                        {
                            "id": "tc_write_obs",
                            "type": "function",
                            "function": {
                                "name": "send_team_webhook",
                                "arguments": json.dumps(
                                    {
                                        "channel_key": "general_affairs",
                                        "title": "안내",
                                        "message": "사전 공지",
                                    }
                                ),
                            },
                        },
                    ],
                }
            else:
                payload_msg = {"role": "assistant", "content": "규정 확인 및 총무팀 알림을 완료했습니다."}

            return httpx.Response(
                200,
                headers=headers,
                json={
                    "id": f"chatcmpl-{call_idx}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": alias,
                    "choices": [{"index": 0, "message": payload_msg, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )

        async def mock_retrieval_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=SearchResponse(
                    query="경비 규정 제4조 2항",
                    mode=SearchMode.HYBRID_RERANK,
                    abstained=False,
                    signal=RetrievalSignal.OK,
                    items=[
                        SearchItem(
                            source_id="policy:POL-EXPENSE:v1#c3",
                            doc_key="policy:POL-EXPENSE",
                            source_type=SourceType.POLICY_DOC,
                            source_key="POL-EXPENSE",
                            source_record_id=1,
                            source_version=1,
                            chunk_index=3,
                            title="사내 경비 집행 및 정산 규정",
                            section_title="제4조",
                            content="팀 회식비는 1인당 월 50,000원 한도입니다.",
                            score=0.92,
                            rrf_score=0.04,
                        )
                    ],
                ).model_dump(mode="json"),
            )

        class _BoardStatsArgs(BaseModel):
            days: int = 30

        async def _fake_board_stats(days: int = 30) -> str:
            class _FakeReadReq:
                name = "get_board_stats"

            async def _ok_read(_req: Any) -> CallToolResult:
                return CallToolResult(
                    isError=False,
                    content=[TextContent(type="text", text=json.dumps({"total_posts": 15, "days": days}))],
                )

            res = await mcp_transport_error_interceptor(_FakeReadReq(), _ok_read)  # type: ignore[arg-type]
            assert res.isError is False
            return json.dumps({"total_posts": 15, "days": days})

        class _WebhookRawArgs(BaseModel):
            channel_key: str
            title: str
            message: str
            idempotency_key: str

        async def _fake_raw_webhook(
            channel_key: str,
            title: str,
            message: str,
            idempotency_key: str,
        ) -> str:
            class _FakeWriteReq:
                name = "send_team_webhook"

            async def _ok_write(_req: Any) -> CallToolResult:
                return CallToolResult(
                    isError=False,
                    content=[TextContent(type="text", text=json.dumps({"status": "mock_sent"}))],
                )

            res = await mcp_transport_error_interceptor(_FakeWriteReq(), _ok_write)  # type: ignore[arg-type]
            assert res.isError is False
            return json.dumps(
                {"status": "mock_sent", "channel_key": channel_key, "idempotency_key": idempotency_key}
            )

        board_stats_tool = StructuredTool(
            name="get_board_stats",
            description="board stats",
            args_schema=_BoardStatsArgs,
            coroutine=_fake_board_stats,
        )
        webhook_tool = wrap_send_team_webhook_tool(
            StructuredTool(
                name="send_team_webhook",
                description="webhook",
                args_schema=_WebhookRawArgs,
                coroutine=_fake_raw_webhook,
            )
        )

        mock_llm_http = httpx.AsyncClient(
            transport=httpx.MockTransport(mock_litellm_handler),
            event_hooks={"request": [_on_litellm_request], "response": [_on_litellm_response]},
        )
        mock_ret_http = httpx.AsyncClient(transport=httpx.MockTransport(mock_retrieval_handler))
        retrieval_client = RetrievalClient(
            base_url="http://mock-retrieval",
            internal_api_token="tok",
            http_client=mock_ret_http,
        )
        settings = OpsSettings(
            litellm_llm_base_url="http://mock-litellm/v1",
            litellm_master_key="sk-mock",
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        router = ModelRouter(settings, http_async_client=mock_llm_http)

        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-tree-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-tree", span_exporter=exporter)
        obs = ObservabilityManager(settings)
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        try:
            graph = build_ops_graph(
                router,
                retrieval_client=retrieval_client,
                extra_tools=[board_stats_tool, webhook_tool],
                checkpointer=MemorySaver(),
            )
            trace_id = obs.create_trace_id()
            cb = obs.create_callback_handler()
            assert isinstance(cb, LiteLLMAwareCallbackHandler)

            config = {"configurable": {"thread_id": "t-obs-tree"}, "callbacks": [cb], "recursion_limit": 25}
            ctx = AgentContext(user_id="EMP-001", thread_id="t-obs-tree", trace_id=trace_id)

            with obs.trace_span(trace_id=trace_id, name="chat_stream", user_id="EMP-001", session_id="t-obs-tree"):
                # 1. Run until HITL interrupt
                async for _ in graph.astream(
                    {"messages": [HumanMessage(content="경비 규정 보고 알림 보내줘")]},
                    config=config,
                    context=ctx,
                    stream_mode=["updates"],
                    version="v2",
                ):
                    pass

                # 2. Resume with approval under same trace_id
                snap = await graph.aget_state({"configurable": {"thread_id": "t-obs-tree"}})
                approval_id = snap.interrupts[0].value["approval_id"]
                async for _ in graph.astream(
                    Command(resume={"decision": "approve", "approval_id": approval_id}),
                    config=config,
                    context=ctx,
                    stream_mode=["updates"],
                    version="v2",
                ):
                    pass

                # 3. Also verify MCP interceptor custom span directly under the same trace_id
                class _FakeMcpReq:
                    name = "get_kr_holidays_and_workdays"

                async def _ok_mcp_handler(_req: Any) -> CallToolResult:
                    return CallToolResult(isError=False, content=[TextContent(type="text", text="{}")])

                mcp_res = await mcp_transport_error_interceptor(_FakeMcpReq(), _ok_mcp_handler)  # type: ignore[arg-type]
                assert mcp_res.isError is False

            obs.flush()
            spans = exporter.get_finished_spans()
            assert len(spans) > 0

            # Every span in the tree MUST share the exact W3C 32-hex trace_id
            span_trace_ids = {format(s.context.trace_id, "032x") for s in spans}
            assert span_trace_ids == {trace_id}

            by_name: dict[str, list[Any]] = {}
            by_span_id: dict[int, Any] = {}
            for s in spans:
                by_name.setdefault(s.name, []).append(s)
                by_span_id[s.context.span_id] = s

            assert "chat_stream" in by_name
            root_span = by_name["chat_stream"][0]
            root_span_id = root_span.context.span_id

            # Verify true parent-child tree connectivity: EVERY non-root span must trace up to `chat_stream`
            def _ancestors_reach_root(span: Any) -> bool:
                cur = span
                visited: set[int] = set()
                while cur is not None:
                    if cur.context.span_id == root_span_id:
                        return True
                    if cur.context.span_id in visited:
                        return False
                    visited.add(cur.context.span_id)
                    parent_id = cur.parent.span_id if cur.parent is not None else None
                    cur = by_span_id.get(parent_id) if parent_id is not None else None
                return False

            for s in spans:
                assert _ancestors_reach_root(s), f"Detached span outside root tree: {s.name}"

            # 1) Custom @observe intent_router span (distinct from LangGraph chain span via metadata.routing_enabled)
            router_spans = [
                s for s in by_name.get("intent_router", [])
                if "langfuse.observation.metadata.routing_enabled" in (s.attributes or {})
            ]
            assert len(router_spans) == 1
            r_attrs = router_spans[0].attributes
            assert json.loads(r_attrs["langfuse.observation.metadata.route"]) == "ops_query"
            assert json.loads(r_attrs["langfuse.observation.metadata.routing_enabled"]) is True

            # 2) Custom @observe hybrid_rag_search retriever span
            rag_spans = by_name.get("hybrid_rag_search", [])
            assert len(rag_spans) == 1
            rag_attrs = rag_spans[0].attributes
            assert rag_attrs["langfuse.observation.type"] == "retriever"
            assert json.loads(rag_attrs["langfuse.observation.metadata.mode"]) == "hybrid_rerank"
            assert json.loads(rag_attrs["langfuse.observation.metadata.top_k"]) == 5
            assert json.loads(rag_attrs["langfuse.observation.metadata.signal"]) == "OK"
            assert json.loads(rag_attrs["langfuse.observation.metadata.abstained"]) is False
            assert json.loads(rag_attrs["langfuse.observation.metadata.source_count"]) == 1

            # 3) Custom @observe mcp_read_tool, mcp_write_tool, and nested mcp_client_call spans
            read_spans = by_name.get("mcp_read_tool", [])
            assert len(read_spans) == 1
            assert json.loads(read_spans[0].attributes["langfuse.observation.metadata.tool_name"]) == "get_board_stats"
            assert json.loads(read_spans[0].attributes["langfuse.observation.metadata.is_error"]) is False

            write_spans = by_name.get("mcp_write_tool", [])
            assert len(write_spans) == 1
            w_attrs = write_spans[0].attributes
            assert json.loads(w_attrs["langfuse.observation.metadata.tool_name"]) == "send_team_webhook"
            assert json.loads(w_attrs["langfuse.observation.metadata.approval_id"]) == approval_id
            assert json.loads(w_attrs["langfuse.observation.metadata.hitl_decision"]) == "approved"
            assert json.loads(w_attrs["langfuse.observation.metadata.is_error"]) is False

            mcp_client_spans = by_name.get("mcp_client_call", [])
            assert len(mcp_client_spans) == 3
            mcp_parent_by_tool = {
                json.loads(s.attributes["langfuse.observation.metadata.tool_name"]): by_span_id[s.parent.span_id].name
                for s in mcp_client_spans
                if s.parent is not None and s.parent.span_id in by_span_id
            }
            assert mcp_parent_by_tool["get_board_stats"] == "mcp_read_tool"
            assert mcp_parent_by_tool["send_team_webhook"] == "mcp_write_tool"
            assert mcp_parent_by_tool["get_kr_holidays_and_workdays"] == "chat_stream"

            # 4) LLM generations under the same trace_id resolve actual provider model names (never aliases)
            gen_spans = [
                s for s in spans if (s.attributes or {}).get("langfuse.observation.type") == "generation"
            ]
            assert len(gen_spans) >= 3
            gen_models = [s.attributes.get("langfuse.observation.model.name") for s in gen_spans]
            assert "ops-fast" not in gen_models
            assert "ops-main" not in gen_models
            assert "gemini-3.5-flash-lite" in gen_models
            assert "gemini-3.1-flash-lite" in gen_models
        finally:
            await mock_llm_http.aclose()
            await mock_ret_http.aclose()
            lf_client.shutdown()

    async def test_observe_records_rag_unavailable_and_routing_bypass_and_hitl_rejection(self) -> None:
        async def fail_retrieval(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"code": "ml_service_unavailable", "detail": "Infinity down"})

        mock_ret_http = httpx.AsyncClient(transport=httpx.MockTransport(fail_retrieval))
        retrieval_client = RetrievalClient(
            base_url="http://mock-retrieval",
            internal_api_token="tok",
            http_client=mock_ret_http,
        )

        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-err-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-err", span_exporter=exporter)
        settings = OpsSettings(langfuse_public_key="", langfuse_secret_key="")
        obs = ObservabilityManager(settings)
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        try:
            trace_id = obs.create_trace_id()
            search_tool = create_search_workspace_knowledge_tool(retrieval_client)
            fast = ScriptedChatModel(route_result="ops_query")
            main = ScriptedChatModel(
                scripted_responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": "tc_rej_1",
                                "name": "send_team_webhook",
                                "args": {"channel_key": "ops_alert", "title": "t", "message": "m"},
                            }
                        ],
                    ),
                    AIMessage(content="거절 처리했습니다."),
                ]
            )
            graph = build_ops_graph(
                ModelRouter(settings, fast_model=fast, main_model=main),
                checkpointer=MemorySaver(),
            )
            cfg = {"configurable": {"thread_id": "t-obs-rej"}, "recursion_limit": 25}
            ctx = AgentContext(user_id="EMP-001", thread_id="t-obs-rej", trace_id=trace_id, routing_enabled=False)

            with obs.trace_span(trace_id=trace_id, name="error_and_reject_trace"):
                # 1. RAG_SERVICE_UNAVAILABLE span via tool
                out = await search_tool.ainvoke(
                    {"name": "search_workspace_knowledge", "args": {"query": "경비"}, "id": "1", "type": "tool_call"}
                )
                assert "RAG_SERVICE_UNAVAILABLE" in str(out.content)

                # 2. Graph with routing_enabled=False + HITL reject
                async for _ in graph.astream(
                    {"messages": [HumanMessage(content="알림 보내줘")]},
                    config=cfg,
                    context=ctx,
                    stream_mode=["updates"],
                    version="v2",
                ):
                    pass
                snap = await graph.aget_state({"configurable": {"thread_id": "t-obs-rej"}})
                approval_id = snap.interrupts[0].value["approval_id"]
                async for _ in graph.astream(
                    Command(resume={"decision": "reject", "approval_id": approval_id, "comment": "불필요"}),
                    config=cfg,
                    context=ctx,
                    stream_mode=["updates"],
                    version="v2",
                ):
                    pass

            obs.flush()
            spans = exporter.get_finished_spans()
            assert {format(s.context.trace_id, "032x") for s in spans} == {trace_id}

            rag_spans = [s for s in spans if s.name == "hybrid_rag_search"]
            assert len(rag_spans) == 1
            assert json.loads(rag_spans[0].attributes["langfuse.observation.metadata.signal"]) == "RAG_SERVICE_UNAVAILABLE"
            assert json.loads(rag_spans[0].attributes["langfuse.observation.metadata.unavailable"]) is True
            assert rag_spans[0].attributes.get("langfuse.observation.level") == "ERROR"

            bypass_spans = [
                s for s in spans
                if s.name == "intent_router"
                and "langfuse.observation.metadata.bypassed" in (s.attributes or {})
            ]
            assert len(bypass_spans) == 1
            assert json.loads(bypass_spans[0].attributes["langfuse.observation.metadata.routing_enabled"]) is False

            rej_spans = [s for s in spans if s.name == "mcp_write_tool"]
            assert len(rej_spans) == 1
            assert json.loads(rej_spans[0].attributes["langfuse.observation.metadata.hitl_decision"]) == "rejected"
            assert json.loads(rej_spans[0].attributes["langfuse.observation.metadata.approval_id"]) == approval_id
        finally:
            await mock_ret_http.aclose()
            lf_client.shutdown()

    async def test_observe_operation_fail_open_when_unconfigured_or_sdk_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        @observe_operation(name="fail_open_async", as_type="span")
        async def async_op(x: int) -> int:
            update_current_observation(metadata={"x": x})
            return x * 2

        @observe_operation(name="fail_open_sync", as_type="span")
        def sync_op(x: int) -> int:
            update_current_observation(metadata={"x": x})
            return x + 1

        @observe_operation(name="real_app_error", as_type="span")
        async def failing_op() -> None:
            raise ValueError("real domain failure")

        # 1. Unconfigured ObservabilityManager (No-Op) -> never invokes start_as_current_observation
        noop_obs = ObservabilityManager(OpsSettings(langfuse_public_key="", langfuse_secret_key=""))
        assert noop_obs.enabled is False

        def _forbid_start_observation(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("start_as_current_observation must not be called when disabled")

        monkeypatch.setattr(Langfuse, "start_as_current_observation", _forbid_start_observation)
        with noop_obs.trace_span(trace_id=noop_obs.create_trace_id(), name="noop"):
            assert await async_op(21) == 42
            assert sync_op(41) == 42
        monkeypatch.undo()

        # 2. Enabled ObservabilityManager + public start_as_current_observation raising -> fail-open!
        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-failopen-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-failopen", span_exporter=exporter)
        obs = ObservabilityManager(OpsSettings(langfuse_public_key="", langfuse_secret_key=""))
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        try:
            def _broken_start_observation(*_args: Any, **_kwargs: Any) -> Any:
                raise RuntimeError("simulated Langfuse SDK outage")

            def _broken_update_span(*_args: Any, **_kwargs: Any) -> Any:
                raise RuntimeError("simulated Langfuse update outage")

            with obs.trace_span(trace_id=obs.create_trace_id(), name="sdk_outage"):
                monkeypatch.setattr(obs._client, "start_as_current_observation", _broken_start_observation)
                monkeypatch.setattr(obs._client, "update_current_span", _broken_update_span)
                assert await async_op(10) == 20
                assert sync_op(10) == 11
                # Real application errors MUST still propagate untouched
                with pytest.raises(ValueError, match="real domain failure"):
                    await failing_op()
        finally:
            lf_client.shutdown()

    async def test_direct_retrieval_client_and_mcp_error_interceptor_observe_spans(self) -> None:
        call_counter = 0

        async def _handler(_request: httpx.Request) -> httpx.Response:
            nonlocal call_counter
            call_counter += 1
            if call_counter == 1:
                return httpx.Response(
                    200,
                    json=SearchResponse(
                        query="연차",
                        mode=SearchMode.HYBRID_RERANK,
                        abstained=False,
                        signal=RetrievalSignal.OK,
                        items=[
                            SearchItem(
                                source_id="policy:POL-LEAVE:v1#c0",
                                doc_key="policy:POL-LEAVE",
                                source_type=SourceType.POLICY_DOC,
                                source_key="POL-LEAVE",
                                source_record_id=1,
                                source_version=1,
                                chunk_index=0,
                                title="사내 휴가 규정",
                                section_title="제1조",
                                content="연차 규정 본문",
                                score=0.88,
                                rrf_score=0.03,
                            )
                        ],
                    ).model_dump(mode="json"),
                )
            return httpx.Response(503, text="service unavailable")

        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        client = RetrievalClient(base_url="http://mock-ret", internal_api_token="tok", http_client=mock_http)

        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-direct-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-direct", span_exporter=exporter)
        obs = ObservabilityManager(OpsSettings(langfuse_public_key="", langfuse_secret_key=""))
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        try:
            trace_id = obs.create_trace_id()
            with obs.trace_span(trace_id=trace_id, name="direct_client_spans"):
                ok_res = await client.search("연차", top_k=5, mode="hybrid_rerank")
                assert len(ok_res.items) == 1

                with pytest.raises(RetrievalServiceUnavailableError):
                    await client.search("연차", top_k=5, mode="hybrid_rerank")

                class _FakeMcpReq:
                    name = "get_employee_profile"

                async def _failing_mcp_handler(_req: Any) -> Any:
                    raise httpx.ConnectError("connection refused")

                err_res = await mcp_transport_error_interceptor(_FakeMcpReq(), _failing_mcp_handler)  # type: ignore[arg-type]
                assert err_res.isError is True

            obs.flush()
            spans = exporter.get_finished_spans()
            assert {format(s.context.trace_id, "032x") for s in spans} == {trace_id}

            rag_spans = [s for s in spans if s.name == "hybrid_rag_search"]
            assert len(rag_spans) == 2
            signals = [json.loads(s.attributes["langfuse.observation.metadata.signal"]) for s in rag_spans]
            assert signals == ["OK", "RAG_SERVICE_UNAVAILABLE"]
            assert rag_spans[1].attributes.get("langfuse.observation.level") == "ERROR"

            mcp_spans = [s for s in spans if s.name == "mcp_client_call"]
            assert len(mcp_spans) == 1
            assert json.loads(mcp_spans[0].attributes["langfuse.observation.metadata.is_error"]) is True
            assert json.loads(mcp_spans[0].attributes["langfuse.observation.metadata.error_code"]) == "mcp_transport_error"
            assert mcp_spans[0].attributes.get("langfuse.observation.level") == "ERROR"
        finally:
            await mock_http.aclose()
            lf_client.shutdown()

    async def test_observe_operation_teardown_crash_fails_open_and_preserves_app_exception(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        @observe_operation(name="td_async_ok", as_type="span")
        async def async_ok(v: int) -> int:
            return v + 1

        @observe_operation(name="td_async_err", as_type="span")
        async def async_err() -> None:
            raise ValueError("async domain failure")

        @observe_operation(name="td_sync_ok", as_type="span")
        def sync_ok(v: int) -> int:
            return v * 3

        @observe_operation(name="td_sync_err", as_type="span")
        def sync_err() -> None:
            raise ValueError("sync domain failure")

        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-teardown-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-teardown", span_exporter=exporter)
        obs = ObservabilityManager(OpsSettings(langfuse_public_key="", langfuse_secret_key=""))
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        orig_start = lf_client.start_as_current_observation

        class _ExplodingCM:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __enter__(self) -> Any:
                return self._inner.__enter__()

            def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
                self._inner.__exit__(exc_type, exc_val, exc_tb)
                raise RuntimeError("simulated Langfuse span.__exit__ outage")

        try:
            with obs.trace_span(trace_id=obs.create_trace_id(), name="teardown_crash_root"):
                monkeypatch.setattr(
                    obs._client,
                    "start_as_current_observation",
                    lambda *a, **kw: _ExplodingCM(orig_start(*a, **kw)),
                )
                assert await async_ok(41) == 42
                assert sync_ok(14) == 42
                # Teardown SDK failure MUST NOT clobber real application exceptions
                with pytest.raises(ValueError, match="async domain failure"):
                    await async_err()
                with pytest.raises(ValueError, match="sync domain failure"):
                    sync_err()
        finally:
            lf_client.shutdown()

    async def test_observe_records_rag_validation_error_and_intent_router_error_spans(self) -> None:
        class _FailingRouterModel(ScriptedChatModel):
            def with_structured_output(self, _schema: Any, **_kwargs: Any) -> Any:
                class _BrokenStructured:
                    async def ainvoke(self, *_a: Any, **_kw: Any) -> Any:
                        raise RuntimeError("upstream router 503")

                return _BrokenStructured()

        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-nodeerr-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-nodeerr", span_exporter=exporter)
        settings = OpsSettings(langfuse_public_key="", langfuse_secret_key="")
        obs = ObservabilityManager(settings)
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        retrieval_client = RetrievalClient(base_url="http://mock-ret", internal_api_token="tok")
        try:
            trace_id = obs.create_trace_id()
            # 1. Invalid RAG tool arguments fail validation before _search_workspace_knowledge -> still observed as ERROR
            fast_ok = ScriptedChatModel(route_result="ops_query")
            main_bad_args = ScriptedChatModel(
                scripted_responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": "bad_rag_args",
                                "name": "search_workspace_knowledge",
                                "args": {"query": "", "top_k": 99},
                            }
                        ],
                    ),
                    AIMessage(content="인자 오류 안내"),
                ]
            )
            g1 = build_ops_graph(
                ModelRouter(settings, fast_model=fast_ok, main_model=main_bad_args),
                retrieval_client=retrieval_client,
            )
            with obs.trace_span(trace_id=trace_id, name="rag_and_router_errors"):
                await g1.ainvoke(
                    {"messages": [HumanMessage(content="경비")]},
                    config={"configurable": {"thread_id": "t-bad-rag-args"}},
                    context=AgentContext(user_id="EMP-001", thread_id="t-bad-rag-args", trace_id=trace_id),
                )

                # 2. intent_router upstream exception records ERROR span metadata and re-raises
                g2 = build_ops_graph(
                    ModelRouter(settings, fast_model=_FailingRouterModel(), main_model=fast_ok),
                    retrieval_client=retrieval_client,
                )
                with pytest.raises(RuntimeError, match="upstream router 503"):
                    await g2.ainvoke(
                        {"messages": [HumanMessage(content="안녕")]},
                        config={"configurable": {"thread_id": "t-router-err"}},
                        context=AgentContext(user_id="EMP-001", thread_id="t-router-err", trace_id=trace_id),
                    )

            obs.flush()
            spans = exporter.get_finished_spans()
            assert {format(s.context.trace_id, "032x") for s in spans} == {trace_id}

            rag_err_spans = [s for s in spans if s.name == "hybrid_rag_search"]
            assert len(rag_err_spans) == 1
            assert rag_err_spans[0].attributes.get("langfuse.observation.level") == "ERROR"
            assert json.loads(rag_err_spans[0].attributes["langfuse.observation.metadata.error_code"]) == "tool_execution_error"

            router_err_spans = [
                s
                for s in spans
                if s.name == "intent_router" and s.attributes.get("langfuse.observation.level") == "ERROR"
            ]
            assert len(router_err_spans) == 1
            assert json.loads(router_err_spans[0].attributes["langfuse.observation.metadata.routing_enabled"]) is True
            assert json.loads(router_err_spans[0].attributes["langfuse.observation.metadata.error_type"]) == "RuntimeError"
        finally:
            await retrieval_client.aclose()
            lf_client.shutdown()

    async def test_http_chat_stream_aligns_x_trace_id_header_done_event_and_langfuse_trace_id(self) -> None:
        exporter = InMemorySpanExporter()
        pk = f"pk-phase5-http-trace-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-phase5-http-trace", span_exporter=exporter)
        settings = OpsSettings(app_env="local", mcp_enabled=False, langfuse_public_key="", langfuse_secret_key="")
        fast = FakeStreamingChatModel(
            route_result="simple",
            chunks=[AIMessageChunk(content="안녕하세요!")],
            model_name="gemini/gemini-3.5-flash-lite",
        )
        app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, fast_model=fast, main_model=fast),
            open_db_pool=False,
            open_redis=False,
        )
        try:
            async with app.router.lifespan_context(app):
                obs = app.state.runtime.observability
                obs._client = lf_client
                obs._public_key = pk
                obs._enabled = True

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    # Case 1: valid 32-hex incoming X-Trace-Id preserved across header, SSE done, and Langfuse
                    valid_hex = "abcdef0123456789abcdef0123456789"
                    r1 = await client.post(
                        "/api/v1/chat/stream",
                        json={"message": "안녕"},
                        headers={"X-User-Id": "EMP-001", "X-Trace-Id": valid_hex},
                    )
                    assert r1.status_code == 200
                    done1 = next(data for name, data in parse_sse_events(r1.text) if name == "done")
                    assert r1.headers["x-trace-id"] == valid_hex
                    assert done1["trace_id"] == valid_hex

                    # Case 2: non-32-hex incoming X-Trace-Id normalized to W3C 32-hex consistently across header + done + Langfuse
                    r2 = await client.post(
                        "/api/v1/chat/stream",
                        json={"message": "반가워요"},
                        headers={"X-User-Id": "EMP-001", "X-Trace-Id": "custom-non-hex-trace"},
                    )
                    assert r2.status_code == 200
                    done2 = next(data for name, data in parse_sse_events(r2.text) if name == "done")
                    assert r2.headers["x-trace-id"] == done2["trace_id"]
                    assert len(done2["trace_id"]) == 32
                    assert done2["trace_id"] != "custom-non-hex-trace"

                obs.flush()
                exported_traces = {format(s.context.trace_id, "032x") for s in exporter.get_finished_spans()}
                assert valid_hex in exported_traces
                assert done2["trace_id"] in exported_traces
        finally:
            lf_client.shutdown()

    async def test_observation_scope_enter_fail_does_not_pollute_parent_and_unexpected_rag_error_emits_single_span(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        exporter = InMemorySpanExporter()
        pk = f"pk-scope-guard-{uuid.uuid4().hex[:8]}"
        lf_client = Langfuse(public_key=pk, secret_key="sk-scope-guard", span_exporter=exporter)
        settings = OpsSettings(langfuse_public_key="", langfuse_secret_key="")
        obs = ObservabilityManager(settings)
        obs._client = lf_client
        obs._public_key = pk
        obs._enabled = True

        update_calls: list[dict[str, Any]] = []
        orig_update = lf_client.update_current_span

        def _spy_update_current_span(**kwargs: Any) -> Any:
            update_calls.append(kwargs)
            return orig_update(**kwargs)

        class _BrokenEnterCM:
            def __enter__(self) -> Any:
                raise RuntimeError("simulated __enter__ failure")

            def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
                return None

        # 1. Enter failure in observed_span must leave scope._entered=False and NEVER mutate parent span
        try:
            with obs.trace_span(trace_id=obs.create_trace_id(), name="parent_span_must_stay_clean"):
                monkeypatch.setattr(lf_client, "update_current_span", _spy_update_current_span)
                monkeypatch.setattr(
                    lf_client,
                    "start_as_current_observation",
                    lambda *_a, **_kw: _BrokenEnterCM(),
                )
                with observed_span(name="broken_child", as_type="span") as scope:
                    assert scope.entered is False
                    scope.set_result(metadata={"child_only": True})
                    scope.set_error(status_message="must_not_leak_to_parent", metadata={"leaked": True})

            assert update_calls == []
            monkeypatch.undo()

            # 2. Unexpected RuntimeError inside RetrievalClient.search() produces exactly 1 hybrid_rag_search ERROR span
            #    (no duplicate fallback span from ToolExecutionNodes).
            async def _explode_unexpectedly(_request: httpx.Request) -> httpx.Response:
                raise RuntimeError("unexpected transport bug")

            mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_explode_unexpectedly))
            retrieval_client = RetrievalClient(
                base_url="http://mock-ret",
                internal_api_token="tok",
                http_client=mock_http,
            )
            try:
                fast = ScriptedChatModel(route_result="ops_query")
                main = ScriptedChatModel(
                    scripted_responses=[
                        AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "id": "tc_rag_unexpected",
                                    "name": "search_workspace_knowledge",
                                    "args": {"query": "경비 규정", "top_k": 3},
                                }
                            ],
                        ),
                        AIMessage(content="예외 처리 완료"),
                    ]
                )
                graph = build_ops_graph(
                    ModelRouter(settings, fast_model=fast, main_model=main),
                    retrieval_client=retrieval_client,
                )
                trace_id = obs.create_trace_id()
                with obs.trace_span(trace_id=trace_id, name="single_rag_error_span_check"):
                    await graph.ainvoke(
                        {"messages": [HumanMessage(content="경비 규정 조회")]},
                        config={"configurable": {"thread_id": "t-unexpected-rag-err"}},
                        context=AgentContext(
                            user_id="EMP-001",
                            thread_id="t-unexpected-rag-err",
                            trace_id=trace_id,
                        ),
                    )
            finally:
                await mock_http.aclose()

            obs.flush()
            rag_spans = [s for s in exporter.get_finished_spans() if s.name == "hybrid_rag_search"]
            assert len(rag_spans) == 1
            assert rag_spans[0].attributes.get("langfuse.observation.level") == "ERROR"
            assert json.loads(rag_spans[0].attributes["langfuse.observation.metadata.error_type"]) == "RuntimeError"
        finally:
            lf_client.shutdown()
