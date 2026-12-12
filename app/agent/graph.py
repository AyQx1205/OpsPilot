"""LangGraph 状态机装配。

图结构与 docs/workflow.md 一致：
START → prepare → understand → validate →(clarify↔validate | retrieve → gather →
decide → request → approve → execute → verify) → finalize → END
"""

from __future__ import annotations

from functools import partial
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.llm.base import LLMClient
from app.agent.nodes.context import ToolClient, make_gather, make_retrieve
from app.agent.nodes.decision import make_approve, make_decide, make_request
from app.agent.nodes.execution import finalize, make_execute, make_verify
from app.agent.nodes.understanding import clarify, make_understand, prepare, validate
from app.agent.state import OpsState
from app.rag.retriever import HybridRetriever


def route_after_validate(state: OpsState, *, max_clarify_rounds: int) -> str:
    if state.get("intent") == "unknown" or not state.get("drafts"):
        return "finalize"
    if not state.get("missing_fields"):
        return "retrieve"
    if state.get("clarify_rounds", 0) >= max_clarify_rounds:
        return "finalize"
    return "clarify"


def route_after_decide(state: OpsState) -> str:
    return "finalize" if state.get("policy", {}).get("decision") == "deny" else "request"


def route_after_request(state: OpsState) -> str:
    if state.get("policy", {}).get("decision") == "need_approval":
        return "approve"
    return "execute"


def route_after_approve(state: OpsState) -> str:
    return "execute" if state.get("approval", {}).get("decision") == "approved" else "finalize"


def route_after_execute(state: OpsState) -> str:
    results = state.get("step_results", [])
    return "verify" if results and all(item.get("ok") for item in results) else "finalize"


def build_graph(
    *,
    llm: LLMClient,
    checkpointer: Any = None,
    max_clarify_rounds: int = 2,
    retriever: HybridRetriever | None = None,
    tool_client: ToolClient | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    settings: Any = None,
) -> CompiledStateGraph:
    """装配工作流。

    `session_factory` 与 `settings` 供 decide/request/approve/execute 访问数据库；
    不传时这些节点按 fail-closed 处理（拒绝执行），不会出现"无审批直接执行"。
    """
    builder: StateGraph[OpsState, None, OpsState, OpsState] = StateGraph(OpsState)

    builder.add_node("prepare", prepare)
    # LangGraph 1.x 对"返回节点函数的工厂"类型推断不精确，这里已知且安全
    builder.add_node("understand", make_understand(llm))  # type: ignore[arg-type]
    builder.add_node("validate", validate)
    builder.add_node("clarify", clarify)
    builder.add_node("retrieve", make_retrieve(retriever))  # type: ignore[arg-type]
    builder.add_node("gather", make_gather(tool_client))  # type: ignore[arg-type]
    builder.add_node("decide", make_decide(session_factory, settings))  # type: ignore[arg-type]
    builder.add_node("request", make_request(session_factory, settings))  # type: ignore[arg-type]
    builder.add_node("approve", make_approve(session_factory, settings))  # type: ignore[arg-type]
    builder.add_node(
        "execute", make_execute(session_factory, settings, tool_client)  # type: ignore[arg-type]
    )
    builder.add_node("verify", make_verify(tool_client))  # type: ignore[arg-type]
    builder.add_node("finalize", finalize)

    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "understand")
    builder.add_edge("understand", "validate")
    builder.add_conditional_edges(
        "validate",
        partial(route_after_validate, max_clarify_rounds=max_clarify_rounds),
        {"clarify": "clarify", "retrieve": "retrieve", "finalize": "finalize"},
    )
    builder.add_edge("clarify", "validate")
    builder.add_edge("retrieve", "gather")
    builder.add_edge("gather", "decide")
    builder.add_conditional_edges(
        "decide", route_after_decide, {"request": "request", "finalize": "finalize"}
    )
    builder.add_conditional_edges(
        "request", route_after_request, {"approve": "approve", "execute": "execute"}
    )
    builder.add_conditional_edges(
        "approve", route_after_approve, {"execute": "execute", "finalize": "finalize"}
    )
    builder.add_conditional_edges(
        "execute", route_after_execute, {"verify": "verify", "finalize": "finalize"}
    )
    builder.add_edge("verify", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)
