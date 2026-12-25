from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from pydantic import BaseModel, ValidationError

from app.ops.api.chat.agent.graph import build_ops_graph
from app.ops.api.chat.agent.nodes.tool_execution import make_approval_id
from app.ops.api.chat.agent.state import AgentContext
from app.ops.api.chat.agent.tools import wrap_employee_profile_tool, wrap_send_team_webhook_tool
from app.ops.api.domain.identity import EmploymentStatus
from app.ops.api.infra.llm import ModelRouter
from app.ops.common.config import OpsSettings
from tests.helpers import ScriptedChatModel


class TestParallelReadWriteHitlAndSha256Approval:
    async def test_parallel_read_and_multi_write_pops_one_write_per_interrupt_with_sha256_id(self) -> None:
        execution_order: list[str] = []
        emp_codes_received: list[str] = []
        webhooks_received: list[dict[str, Any]] = []

        class _RawEmpArgs(BaseModel):
            emp_code: str

        async def _raw_emp(emp_code: str) -> str:
            execution_order.append("read:get_employee_profile")
            emp_codes_received.append(emp_code)
            return json.dumps({"emp_code": emp_code, "remaining_leave_days": 12.5})

        raw_emp_tool = StructuredTool(
            name="get_employee_profile",
            description="raw emp",
            args_schema=_RawEmpArgs,
            coroutine=_raw_emp,
        )

        class _RawWebhookArgs(BaseModel):
            channel_key: str
            title: str
            message: str
            idempotency_key: str

        async def _raw_webhook(channel_key: str, title: str, message: str, idempotency_key: str) -> str:
            execution_order.append(f"write:{channel_key}")
            webhooks_received.append(
                {
                    "channel_key": channel_key,
                    "title": title,
                    "message": message,
                    "idempotency_key": idempotency_key,
                }
            )
            return json.dumps({"status": "mock_sent", "idempotency_key": idempotency_key})

        raw_webhook_tool = StructuredTool(
            name="send_team_webhook",
            description="raw webhook",
            args_schema=_RawWebhookArgs,
            coroutine=_raw_webhook,
        )

        wrapped_emp = wrap_employee_profile_tool(raw_emp_tool)
        wrapped_webhook = wrap_send_team_webhook_tool(raw_webhook_tool)

        long_w1_id = "call_w1__thought__" + ("a" * 96)
        long_w2_id = "call_w2__thought__" + ("b" * 96)

        main = ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        # Spoofed emp_code from LLM MUST be ignored in favor of context.user_id!
                        {"id": "call_read_1", "name": "get_employee_profile", "args": {"emp_code": "EMP-999"}},
                        {
                            "id": long_w1_id,
                            "name": "send_team_webhook",
                            "args": {"channel_key": "general_affairs", "title": "휴가 안내", "message": "수~금 휴가"},
                        },
                        {
                            "id": long_w2_id,
                            "name": "send_team_webhook",
                            "args": {"channel_key": "ops_alert", "title": "운영 공유", "message": "부재 공유"},
                        },
                    ],
                ),
                AIMessage(content="연차 조회 및 두 건의 팀 알림 발송을 모두 완료했습니다."),
            ]
        )
        settings = OpsSettings(mcp_enabled=False, max_iterations=4)
        graph = build_ops_graph(
            ModelRouter(settings, chat_model=main),
            extra_tools=[wrapped_emp, wrapped_webhook],
            checkpointer=MemorySaver(),
        )

        thread_id = "thread-hitl-parallel"
        cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 25, "metadata": {"user_id": "EMP-001"}}
        ctx = AgentContext(
            user_id="EMP-001",
            user_key="EMP-001",
            emp_code="EMP-001",
            employment_status=EmploymentStatus.ACTIVE,
            thread_id=thread_id,
            max_iterations=4,
        )

        # Turn 1: Read runs first, then pauses on Write #1 ONLY
        await graph.ainvoke(
            {"messages": [HumanMessage(content="연차 확인하고 알림 2건 보내줘")]}, config=cfg, context=ctx
        )
        snap1 = await graph.aget_state({"configurable": {"thread_id": thread_id}})

        assert execution_order == ["read:get_employee_profile"]
        assert emp_codes_received == ["EMP-001"]  # Server forced authenticated user_id!
        assert webhooks_received == []  # Zero side effects before approval!
        assert len(snap1.interrupts) == 1

        intr1 = snap1.interrupts[0].value
        expected_aid_1 = f"{thread_id}:{hashlib.sha256(long_w1_id.encode('utf-8')).hexdigest()[:16]}"
        assert intr1["approval_id"] == expected_aid_1
        assert intr1["approval_id"] == make_approval_id(thread_id, long_w1_id)
        assert intr1["tool_name"] == "send_team_webhook"
        assert intr1["arguments"]["channel_key"] == "general_affairs"
        assert intr1["remaining_writes"] == 1
        # Original long tool_call['id'] MUST remain untouched inside turn_messages
        orig_ai = snap1.values["turn_messages"][0]
        assert orig_ai.tool_calls[1]["id"] == long_w1_id

        # Resume #1 (approve Write #1) -> executes Write #1, then pauses on Write #2 in a separate checkpoint!
        await graph.ainvoke(
            Command(resume={"decision": "approve", "approval_id": expected_aid_1}), config=cfg, context=ctx
        )
        snap2 = await graph.aget_state({"configurable": {"thread_id": thread_id}})

        assert len(webhooks_received) == 1
        assert webhooks_received[0]["channel_key"] == "general_affairs"
        assert webhooks_received[0]["idempotency_key"] == expected_aid_1
        assert len(snap2.interrupts) == 1

        intr2 = snap2.interrupts[0].value
        expected_aid_2 = make_approval_id(thread_id, long_w2_id)
        assert intr2["approval_id"] == expected_aid_2
        assert intr2["arguments"]["channel_key"] == "ops_alert"

        # Resume #2 (approve Write #2) -> executes Write #2 and completes turn
        final = await graph.ainvoke(
            Command(resume={"decision": "approve", "approval_id": expected_aid_2}),
            config=cfg,
            context=ctx,
        )
        assert len(webhooks_received) == 2
        assert webhooks_received[1]["channel_key"] == "ops_alert"
        assert webhooks_received[1]["idempotency_key"] == expected_aid_2
        assert execution_order == ["read:get_employee_profile", "write:general_affairs", "write:ops_alert"]
        assert final["stop_reason"] == "completed"
        assert final["messages"][-1].content == "연차 조회 및 두 건의 팀 알림 발송을 모두 완료했습니다."

    async def test_hitl_rejection_executes_zero_webhooks_and_sets_hitl_rejected(self) -> None:
        webhook_calls: list[dict[str, Any]] = []

        class _RawWebhookArgs(BaseModel):
            channel_key: str
            title: str
            message: str
            idempotency_key: str

        async def _raw_webhook(**kwargs: Any) -> str:
            webhook_calls.append(kwargs)
            return json.dumps({"status": "mock_sent"})

        wrapped_webhook = wrap_send_team_webhook_tool(
            StructuredTool(
                name="send_team_webhook",
                description="raw webhook",
                args_schema=_RawWebhookArgs,
                coroutine=_raw_webhook,
            )
        )

        main = ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_reject_1",
                            "name": "send_team_webhook",
                            "args": {"channel_key": "ops_alert", "title": "알림", "message": "테스트"},
                        }
                    ],
                ),
                AIMessage(content="요청하신 알림 발송이 거절되어 실행하지 않았습니다."),
            ]
        )
        settings = OpsSettings(mcp_enabled=False)
        graph = build_ops_graph(
            ModelRouter(settings, chat_model=main),
            extra_tools=[wrapped_webhook],
            checkpointer=MemorySaver(),
        )

        thread_id = "thread-hitl-reject"
        cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 25}
        ctx = AgentContext(user_id="EMP-001", thread_id=thread_id)

        await graph.ainvoke({"messages": [HumanMessage(content="알림 보내줘")]}, config=cfg, context=ctx)
        snap = await graph.aget_state({"configurable": {"thread_id": thread_id}})
        approval_id = snap.interrupts[0].value["approval_id"]

        final = await graph.ainvoke(
            Command(resume={"decision": "reject", "approval_id": approval_id, "comment": "취소합니다"}),
            config=cfg,
            context=ctx,
        )
        assert webhook_calls == []
        assert final["stop_reason"] == "hitl_rejected"
        assert "거절" in final["messages"][-1].content
        # Post-rejection reasoner call MUST have NO bound tools so model cannot retry the rejected write
        assert main.call_log[-1]["bound_tools"] is None

    def test_wrap_send_team_webhook_derives_dynamic_channel_enum_from_mcp_schema(self) -> None:
        async def _raw_webhook(channel_key: str, title: str, message: str, idempotency_key: str) -> str:
            return json.dumps(
                {"channel_key": channel_key, "title": title, "message": message, "idempotency_key": idempotency_key}
            )

        raw_with_enum = StructuredTool(
            name="send_team_webhook",
            description="raw dynamic webhook",
            args_schema={
                "type": "object",
                "properties": {
                    "channel_key": {"type": "string", "enum": ["billing", "security_ops"]},
                    "title": {"type": "string"},
                    "message": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
                "required": ["channel_key", "title", "message", "idempotency_key"],
            },
            coroutine=_raw_webhook,
        )
        wrapped = wrap_send_team_webhook_tool(raw_with_enum)
        assert "'billing'" in wrapped.description
        assert "'security_ops'" in wrapped.description

        schema_cls = wrapped.args_schema
        assert isinstance(schema_cls, type) and issubclass(schema_cls, BaseModel)
        valid = schema_cls.model_validate({"channel_key": "billing", "title": "알림", "message": "내용"})
        assert valid.model_dump()["channel_key"] == "billing"
        # Disallowed or old hardcoded channels must fail schema validation before HITL
        for bad_channel in ("general_affairs", "spoofed_channel"):
            with pytest.raises(ValidationError):
                schema_cls.model_validate({"channel_key": bad_channel, "title": "알림", "message": "내용"})

    async def test_execute_read_tools_runs_concurrently_and_preserves_order(self) -> None:
        class _DelayArgs(BaseModel):
            tag: str

        completion_order: list[str] = []

        async def _slow_read_a(tag: str) -> str:
            await asyncio.sleep(0.09)
            completion_order.append("a")
            return f"result-a:{tag}"

        async def _slow_read_b(tag: str) -> str:
            await asyncio.sleep(0.03)
            completion_order.append("b")
            return f"result-b:{tag}"

        tool_a = StructuredTool(name="slow_read_a", description="a", args_schema=_DelayArgs, coroutine=_slow_read_a)
        tool_b = StructuredTool(name="slow_read_b", description="b", args_schema=_DelayArgs, coroutine=_slow_read_b)

        main = ScriptedChatModel(
            scripted_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "call_1", "name": "slow_read_a", "args": {"tag": "first"}},
                        {"id": "call_2", "name": "slow_read_b", "args": {"tag": "second"}},
                    ],
                ),
                AIMessage(content="두 읽기 도구를 병렬로 조회했습니다."),
            ]
        )
        settings = OpsSettings(mcp_enabled=False)
        graph = build_ops_graph(
            ModelRouter(settings, chat_model=main),
            extra_tools=[tool_a, tool_b],
            checkpointer=MemorySaver(),
        )
        tid = "t-parallel-read-gather"
        observed_tool_msgs: list[tuple[str, str]] = []
        final_answer = ""
        t0 = time.perf_counter()
        async for part in graph.astream(
            {"messages": [HumanMessage(content="병렬 조회")]},
            config={"configurable": {"thread_id": tid}, "recursion_limit": 25},
            context=AgentContext(user_id="EMP-001", thread_id=tid),
            stream_mode=["updates"],
            version="v2",
        ):
            data = part.get("data") or {}
            if "execute_read_tools" in data:
                for msg in data["execute_read_tools"].get("turn_messages", []):
                    if getattr(msg, "type", "") == "tool":
                        observed_tool_msgs.append((str(msg.tool_call_id), str(msg.content)))
            if "finalize_turn" in data:
                for msg in data["finalize_turn"].get("messages", []):
                    final_answer = str(msg.content)
        elapsed = time.perf_counter() - t0
        # Even though tool_b finishes before tool_a, total time is bounded by max (~0.09s) and order stays [call_1, call_2]
        assert elapsed < 0.15
        assert completion_order == ["b", "a"]
        assert final_answer == "두 읽기 도구를 병렬로 조회했습니다."
        assert observed_tool_msgs == [
            ("call_1", "result-a:first"),
            ("call_2", "result-b:second"),
        ]
