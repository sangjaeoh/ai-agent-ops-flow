from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph

from app.ops.agent.nodes import (
    MIN_PRUNE_MESSAGES,
    NODE_TIER_MAP,
    STREAMABLE_NODES,
    CompressionNodes,
    ReasoningNodes,
    ToolExecutionNodes,
    extract_streamable_text,
    make_approval_id,
    select_messages_to_prune,
    should_stream_chunk,
)
from app.ops.agent.prompts import RouteDecision
from app.ops.agent.state import AgentContext, AgentNode, AgentState
from app.ops.agent.tools import (
    adapt_mcp_tools,
    create_search_workspace_knowledge_tool,
)
from app.ops.llm import ModelRouter
from app.ops.mcp_client import McpClient
from app.ops.metrics import MetricsRegistry
from app.ops.retrieval_client import RetrievalClient


def build_ops_graph(
    model_router: ModelRouter,
    *,
    retrieval_client: RetrievalClient | None = None,
    mcp_client: McpClient | None = None,
    extra_tools: Sequence[BaseTool] | None = None,
    metrics: MetricsRegistry | None = None,
    checkpointer: Any | None = None,
    store: Any | None = None,
) -> Any:
    """Bounded ReAct, 단건 HITL 쓰기 승인, 메모리·압축 노드를 결합한 LangGraph StateGraph를 조립한다."""
    local_tools: list[BaseTool] = []
    if retrieval_client is not None:
        local_tools.append(create_search_workspace_knowledge_tool(retrieval_client, metrics=metrics))
    if extra_tools:
        local_tools.extend(extra_tools)

    async def _provide_tools() -> list[BaseTool]:
        combined = list(local_tools)
        if mcp_client is not None and mcp_client.enabled:
            raw_mcp_tools = await mcp_client.get_tools()
            if raw_mcp_tools:
                combined.extend(adapt_mcp_tools(raw_mcp_tools))
        return combined

    reasoning = ReasoningNodes(model_router=model_router, tool_provider=_provide_tools)
    tool_exec = ToolExecutionNodes(tool_provider=_provide_tools)
    compression = CompressionNodes(model_router=model_router)

    builder = StateGraph(AgentState, context_schema=AgentContext)
    # LangGraph JsonPlusSerializer 체크포인트 호환을 위해 노드 키는 평문 str(.value)로 등록한다.
    builder.add_node(AgentNode.PREPARE_TURN.value, reasoning.prepare_turn)
    builder.add_node(AgentNode.INTENT_ROUTER.value, reasoning.intent_router)
    builder.add_node(AgentNode.SIMPLE_ANSWER.value, reasoning.simple_answer)
    builder.add_node(AgentNode.AGENT_REASONER.value, reasoning.agent_reasoner)
    builder.add_node(AgentNode.EXECUTE_READ_TOOLS.value, tool_exec.execute_read_tools)
    builder.add_node(AgentNode.EXECUTE_WRITE_TOOL.value, tool_exec.execute_write_tool)
    builder.add_node(AgentNode.FINALIZE_TURN.value, reasoning.finalize_turn)
    builder.add_node(AgentNode.SUMMARIZE_AND_PRUNE.value, compression.summarize_and_prune)

    builder.add_edge(START, AgentNode.PREPARE_TURN.value)
    builder.add_conditional_edges(
        AgentNode.PREPARE_TURN.value,
        reasoning.entry_selector,
        {
            AgentNode.INTENT_ROUTER.value: AgentNode.INTENT_ROUTER.value,
            AgentNode.AGENT_REASONER.value: AgentNode.AGENT_REASONER.value,
        },
    )
    builder.add_conditional_edges(
        AgentNode.INTENT_ROUTER.value,
        reasoning.route_selector,
        {
            AgentNode.SIMPLE_ANSWER.value: AgentNode.SIMPLE_ANSWER.value,
            AgentNode.AGENT_REASONER.value: AgentNode.AGENT_REASONER.value,
        },
    )
    builder.add_conditional_edges(
        AgentNode.SIMPLE_ANSWER.value,
        compression.route_after_simple,
        {
            AgentNode.SUMMARIZE_AND_PRUNE.value: AgentNode.SUMMARIZE_AND_PRUNE.value,
            "end": END,
        },
    )
    builder.add_conditional_edges(
        AgentNode.AGENT_REASONER.value,
        reasoning.route_after_reasoner,
        {
            AgentNode.EXECUTE_READ_TOOLS.value: AgentNode.EXECUTE_READ_TOOLS.value,
            AgentNode.EXECUTE_WRITE_TOOL.value: AgentNode.EXECUTE_WRITE_TOOL.value,
            AgentNode.FINALIZE_TURN.value: AgentNode.FINALIZE_TURN.value,
        },
    )
    builder.add_conditional_edges(
        AgentNode.EXECUTE_READ_TOOLS.value,
        tool_exec.route_after_read_tools,
        {
            AgentNode.EXECUTE_WRITE_TOOL.value: AgentNode.EXECUTE_WRITE_TOOL.value,
            AgentNode.AGENT_REASONER.value: AgentNode.AGENT_REASONER.value,
        },
    )
    builder.add_conditional_edges(
        AgentNode.EXECUTE_WRITE_TOOL.value,
        tool_exec.route_after_write_tool,
        {
            AgentNode.EXECUTE_WRITE_TOOL.value: AgentNode.EXECUTE_WRITE_TOOL.value,
            AgentNode.AGENT_REASONER.value: AgentNode.AGENT_REASONER.value,
        },
    )
    builder.add_conditional_edges(
        AgentNode.FINALIZE_TURN.value,
        compression.route_after_finalize,
        {
            AgentNode.SUMMARIZE_AND_PRUNE.value: AgentNode.SUMMARIZE_AND_PRUNE.value,
            "end": END,
        },
    )
    builder.add_edge(AgentNode.SUMMARIZE_AND_PRUNE.value, END)

    return builder.compile(checkpointer=checkpointer, store=store)


__all__ = [
    "MIN_PRUNE_MESSAGES",
    "NODE_TIER_MAP",
    "STREAMABLE_NODES",
    "AgentContext",
    "AgentState",
    "RouteDecision",
    "build_ops_graph",
    "extract_streamable_text",
    "make_approval_id",
    "select_messages_to_prune",
    "should_stream_chunk",
]
