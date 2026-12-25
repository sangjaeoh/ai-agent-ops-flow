from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.ops.api.chat.agent.graph import build_ops_graph
from app.ops.api.chat.agent.state import AgentContext
from app.ops.api.chat.agent.tools import NO_RELEVANT_DOCUMENTS_SIGNAL, RAG_SERVICE_UNAVAILABLE_SIGNAL
from app.ops.api.core.auth import get_current_user
from app.ops.api.core.metrics import MetricsRegistry
from app.ops.api.domain.identity import ActorRole, CurrentUser, EmploymentStatus
from app.ops.api.infra.llm import ModelRouter
from app.ops.api.infra.mcp_client import McpClient
from app.ops.api.infra.observability import LiteLLMAwareCallbackHandler, ObservabilityManager
from app.ops.api.infra.retrieval_client import RetrievalClient
from app.ops.api.main import create_app
from app.ops.common.config import OpsSettings
from app.shared.contracts.ids import new_uuidv7
from tests.helpers import FakeStreamingChatModel, ScriptedChatModel, parse_sse_events


def _litellm_base_url() -> str:
    port = os.environ.get("LITELLM_HOST_PORT", "4000").strip() or "4000"
    return f"http://127.0.0.1:{port}/v1"


def _internal_api_token() -> str:
    return os.environ.get("INTERNAL_API_TOKEN", "dev-internal-token").strip() or "dev-internal-token"


def _mcp_api_token() -> str:
    return os.environ.get("MCP_API_TOKEN", "dev-mcp-secret").strip() or "dev-mcp-secret"


def _litellm_master_key() -> str:
    return os.environ.get("LITELLM_MASTER_KEY", "dev-litellm-master-key").strip() or "dev-litellm-master-key"


def _wait_for_container_healthy(service: str, *, timeout_sec: float = 90.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        cid_res = subprocess.run(
            ["docker", "compose", "ps", "-q", service],
            capture_output=True,
            text=True,
            check=False,
        )
        cid = cid_res.stdout.strip()
        if cid:
            status_res = subprocess.run(
                ["docker", "inspect", "--format", "{{.State.Health.Status}}", cid],
                capture_output=True,
                text=True,
                check=False,
            )
            if status_res.stdout.strip() == "healthy":
                return
        time.sleep(1.0)
    raise RuntimeError(f"Timed out waiting for container '{service}' to become healthy.")


@pytest.mark.live_llm
@pytest.mark.asyncio
async def test_litellm_pre_stream_fallback_and_langfuse_real_model_attribution() -> None:
    """Verify `ops-chat` real Gemini model attribution via Langfuse OTel trace_span."""
    settings = OpsSettings(
        _env_file=None,
        app_env="local",
        litellm_llm_base_url=_litellm_base_url(),
        litellm_master_key=_litellm_master_key(),
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    exporter = InMemorySpanExporter()
    lf_client = Langfuse(
        public_key="pk-live-llm-test",
        secret_key="sk-live-llm-test",
        span_exporter=exporter,
    )
    obs = ObservabilityManager(settings)
    obs._client = lf_client
    obs._public_key = "pk-live-llm-test"
    obs._enabled = True

    router = ModelRouter(settings)
    try:
        with obs.trace_span(trace_id=obs.create_trace_id(), name="live_llm_chat_test", user_id="EMP-001") as cb:
            assert isinstance(cb, LiteLLMAwareCallbackHandler)
            chat_model = router.get_model("ops-chat")
            chunks = [
                chunk
                async for chunk in chat_model.astream(
                    [HumanMessage(content="연결 테스트입니다. 'OK'라고 짧게 답해 주세요.")],
                    config={"callbacks": [cb]},
                )
            ]

        text = "".join(str(c.content) for c in chunks if isinstance(c.content, str))
        assert text.strip()
        assert cb.last_resolved_model is not None
        assert cb.last_resolved_model not in ("ops-chat", "ops-chat-fallback")

        obs.flush()
        gen_spans = [
            s
            for s in exporter.get_finished_spans()
            if (s.attributes or {}).get("langfuse.observation.type") == "generation"
        ]
        assert len(gen_spans) >= 1
        recorded_models = [s.attributes.get("langfuse.observation.model.name") for s in gen_spans]
        assert cb.last_resolved_model in recorded_models
        assert "ops-chat" not in recorded_models
    finally:
        await router.aclose()
        lf_client.shutdown()


@pytest.mark.infra_chaos
@pytest.mark.asyncio
async def test_infinity_outage_fail_closed_preserves_api_ready_simple_chat_and_mcp_rdb() -> None:
    """Stop `infinity` and verify /ready 200, simple chat, MCP RDB stay healthy while RAG fails closed with 0 retries."""
    await asyncio.to_thread(
        subprocess.run,
        ["docker", "compose", "stop", "infinity"],
        check=True,
        capture_output=True,
        text=True,
    )

    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            # 1. api /ready MUST remain 200 OK (isolated from Infinity / retrieval-service)
            ready_resp = await http.get("http://127.0.0.1:8000/ready")
            assert ready_resp.status_code == 200
            assert ready_resp.json() == {"status": "ready", "ops_db": "ok", "draining": False}

            # 2. Direct retrieval-service /v1/search MUST fail fast with 503 (ML num_retries=0)
            started = time.monotonic()
            search_resp = await http.post(
                "http://127.0.0.1:8002/v1/search",
                json={"query": "경비 규정 제4조 2항", "top_k": 5, "mode": "hybrid_rerank"},
                headers={"Authorization": f"Bearer {_internal_api_token()}"},
            )
            elapsed = time.monotonic() - started
            assert search_resp.status_code == 503
            # Fast failure confirms LiteLLM ML num_retries=0 (no repeated 4s+8s retry loops)
            assert elapsed < 10.0, f"Expected fast fail-closed on Infinity outage, took {elapsed:.2f}s"

        # 3. MCP RDB path (live mcp-server:8001) MUST remain fully operational during Infinity outage
        live_mcp = McpClient(
            server_url="http://127.0.0.1:8001/mcp",
            api_token=_mcp_api_token(),
            enabled=True,
        )
        try:
            mcp_tools = await live_mcp.load_tools()
            by_name = {t.name: t for t in mcp_tools}
            assert "list_active_policies" in by_name
            assert "get_board_stats" in by_name
            stats_raw = await by_name["get_board_stats"].ainvoke({"days": 30})
            stats_data = json.loads(stats_raw[0]["text"])
            assert "total_posts" in stats_data
        finally:
            await live_mcp.aclose()

        # 4. Simple chat path MUST remain fully operational during Infinity outage
        settings = OpsSettings(
            _env_file=None,
            app_env="local",
            retrieval_service_url="http://127.0.0.1:8002",
            internal_api_token=_internal_api_token(),
            mcp_enabled=False,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
        simple_chat = FakeStreamingChatModel(
            chunks=[AIMessageChunk(content=[{"type": "text", "text": "안녕하세요! 단순 대화는 정상입니다."}])],
        )
        simple_app = create_app(
            settings=settings,
            model_router=ModelRouter(settings, chat_model=simple_chat),
            open_db_pool=False,
            open_redis=False,
        )
        chaos_user = CurrentUser(
            id=new_uuidv7(),
            user_key="EMP-001",
            display_name="김민수",
            actor_role=ActorRole.MEMBER,
            employee_id=new_uuidv7(),
            emp_code="EMP-001",
            employment_status=EmploymentStatus.ACTIVE,
        )
        simple_app.dependency_overrides[get_current_user] = lambda: chaos_user
        async with simple_app.router.lifespan_context(simple_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=simple_app),
                base_url="http://test",
            ) as client:
                simple_resp = await client.post(
                    "/api/v1/chat/stream",
                    json={"message": "안녕하세요"},
                    headers={"X-User-Id": "EMP-001"},
                )
            assert simple_resp.status_code == 200
            simple_events = parse_sse_events(simple_resp.text)
            assert any(name == "done" and data["stop_reason"] == "completed" for name, data in simple_events)

        # 5. Agent RAG tool hitting live retrieval-service:8002 returns RAG_SERVICE_UNAVAILABLE (NOT NO_RELEVANT_DOCUMENTS)
        #    with api_rag_unavailable_total incremented and 0 search retries
        metrics = MetricsRegistry()
        retrieval_client = RetrievalClient(
            base_url="http://127.0.0.1:8002",
            internal_api_token=_internal_api_token(),
        )
        try:
            search_calls = 0
            orig_search = retrieval_client.search

            async def _counting_search(*args: Any, **kwargs: Any) -> Any:
                nonlocal search_calls
                search_calls += 1
                return await orig_search(*args, **kwargs)

            retrieval_client.search = _counting_search  # type: ignore[method-assign]

            chat_ops = ScriptedChatModel(
                scripted_responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {"id": "chaos_rag_1", "name": "search_workspace_knowledge", "args": {"query": "경비 규정"}}
                        ],
                    ),
                    # Even if model tries to loop searching, guardrail stops it with 0 extra searches!
                    AIMessage(
                        content="",
                        tool_calls=[
                            {"id": "chaos_rag_2", "name": "search_workspace_knowledge", "args": {"query": "재시도"}}
                        ],
                    ),
                    AIMessage(
                        content="사내 문서 검색 서비스에 일시적인 장애가 발생했습니다. 잠시 후 다시 시도해 주세요."
                    ),
                ]
            )
            graph = build_ops_graph(
                ModelRouter(settings, chat_model=chat_ops),
                retrieval_client=retrieval_client,
                metrics=metrics,
            )

            chaos_tid = str(new_uuidv7())
            observed_tool_texts: list[str] = []
            async for part in graph.astream(
                {"messages": [HumanMessage(content="경비 규정 알려줘")]},
                config={"configurable": {"thread_id": chaos_tid}, "recursion_limit": 25},
                context=AgentContext(
                    user_id=str(chaos_user.id),
                    user_key=chaos_user.user_key,
                    emp_code=chaos_user.emp_code,
                    employment_status=chaos_user.employment_status,
                    thread_id=chaos_tid,
                ),
                stream_mode=["updates"],
                version="v2",
            ):
                data = part.get("data") or {}
                if "execute_read_tools" in data:
                    for m in data["execute_read_tools"].get("turn_messages", []):
                        if getattr(m, "type", None) == "tool":
                            observed_tool_texts.append(str(m.content))

            assert search_calls == 1, f"Expected exactly 1 RAG search call (0 retries), got {search_calls}"
            assert metrics.rag_unavailable_total._value.get() == 1.0
            assert any(RAG_SERVICE_UNAVAILABLE_SIGNAL in t for t in observed_tool_texts)
            assert not any(NO_RELEVANT_DOCUMENTS_SIGNAL in t for t in observed_tool_texts)
        finally:
            await retrieval_client.aclose()
    finally:
        # Always restore Infinity and confirm it returns to healthy before exiting
        await asyncio.to_thread(
            subprocess.run,
            ["docker", "compose", "start", "infinity"],
            check=True,
            capture_output=True,
            text=True,
        )
        await asyncio.to_thread(_wait_for_container_healthy, "infinity", timeout_sec=90.0)
        # Also verify retrieval-service recovers to 200 on /v1/search
        async with httpx.AsyncClient(timeout=15.0) as http:
            recover_resp = await http.post(
                "http://127.0.0.1:8002/v1/search",
                json={"query": "경비 규정", "top_k": 3, "mode": "hybrid_rerank"},
                headers={"Authorization": f"Bearer {_internal_api_token()}"},
            )
            assert recover_resp.status_code == 200
