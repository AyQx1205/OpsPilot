"""取证阶段：知识检索与只读预检。

- `retrieve`：BM25 + Milvus 混合检索，向量库不可用时自动降级为纯 BM25；
- `gather`：通过 MCP 只读工具并行取证（配额、部署、成员、已有权限）。

两者都不允许阻断主流程：任何失败都按"无上下文"处理并记录告警。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any, Protocol

from app.agent.state import OpsState, RequestDraft
from app.rag.retriever import HybridRetriever

logger = logging.getLogger(__name__)

NodeFn = Callable[[OpsState], Coroutine[Any, Any, dict[str, Any]]]
RETRIEVE_TOP_K = 5
MAX_QUERY_CHARS = 500


class ToolClient(Protocol):
    """只依赖一个最小能力，便于单测注入假实现、也避免 Agent 依赖 MCP SDK。"""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


def build_query(state: OpsState) -> str:
    """把原始需求与已提取参数拼成检索语句，参数能提升条款命中率。"""
    parts: list[str] = [state.get("raw_input", "")]
    for draft in state.get("drafts", []):
        parts.append(draft["type"])
        for value in draft["payload"].values():
            if isinstance(value, int | float | str):
                parts.append(str(value))
    return " ".join(part for part in parts if part)[:MAX_QUERY_CHARS]


def make_retrieve(retriever: HybridRetriever | None) -> NodeFn:
    async def retrieve(state: OpsState) -> dict[str, Any]:
        if retriever is None:
            return {"knowledge": []}
        query = build_query(state)
        try:
            chunks = await retriever.retrieve(query, top_k=RETRIEVE_TOP_K)
        except Exception as exc:
            logger.warning(
                "agent.retrieve_failed",
                extra={"event": "retrieve", "error_code": type(exc).__name__},
            )
            return {"knowledge": []}
        logger.info(
            "agent.retrieve_done",
            extra={"event": "retrieve", "status": len(chunks)},
        )
        return {"knowledge": [chunk.brief() for chunk in chunks]}

    return retrieve


def check_key(draft_index: int, tool: str) -> str:
    """取证结果的键：按 draft 下标隔离，避免同工具多 draft 互相覆盖。"""
    return f"{draft_index}:{tool}"


async def _call(
    client: ToolClient,
    tool: str,
    arguments: dict[str, Any],
    checks: dict[str, Any],
    errors: list[dict[str, Any]],
    *,
    draft_index: int,
) -> dict[str, Any] | None:
    """调用一个只读工具，成功写入 checks，失败写入 errors，永不抛错。"""
    try:
        data = await client.call_tool(tool, arguments)
    except Exception as exc:
        code = getattr(exc, "code", type(exc).__name__)
        logger.warning(
            "agent.gather_tool_failed",
            extra={"event": "gather", "tool": tool, "error_code": str(code)},
        )
        errors.append(
            {
                "tool": tool,
                "draft_index": draft_index,
                "code": str(code),
                "message": str(exc),
            }
        )
        return None
    checks[check_key(draft_index, tool)] = data
    return data


async def _gather_permission(
    client: ToolClient,
    *,
    actor: int,
    project_id: int,
    draft: RequestDraft,
    checks: dict[str, Any],
    errors: list[dict[str, Any]],
    draft_index: int,
) -> None:
    """先查成员拿到目标用户 id，再查该用户已有的权限码（用于避免重复授予）。"""
    members = await _call(
        client,
        "query_project_members",
        {"actor": actor, "project_id": project_id},
        checks,
        errors,
        draft_index=draft_index,
    )
    target = draft["payload"].get("target_user")
    codes = draft["payload"].get("codes") or []
    if not isinstance(members, dict) or not isinstance(target, str) or not codes:
        return
    user_id = next(
        (
            item.get("user_id")
            for item in members.get("items", [])
            if item.get("username") == target
        ),
        None,
    )
    if user_id is None:
        errors.append(
            {
                "tool": "query_project_members",
                "draft_index": draft_index,
                "code": "TARGET_NOT_MEMBER",
                "message": target,
            }
        )
        return
    await _call(
        client,
        "check_permission",
        {
            "actor": actor,
            "project_id": project_id,
            "user_id": user_id,
            "permission_codes": list(codes),
        },
        checks,
        errors,
        draft_index=draft_index,
    )


def make_gather(client: ToolClient | None) -> NodeFn:
    async def gather(state: OpsState) -> dict[str, Any]:
        project_id = state.get("project_id")
        actor = state.get("user_id")
        if client is None or project_id is None or actor is None:
            return {"tool_context": {}}

        checks: dict[str, Any] = {}
        errors: list[dict[str, Any]] = []
        tasks: list[Coroutine[Any, Any, Any]] = []
        for draft_index, draft in enumerate(state.get("drafts", [])):
            payload = draft["payload"]
            if draft["type"] == "resource":
                tasks.append(
                    _call(
                        client,
                        "check_quota",
                        {
                            "actor": actor,
                            "project_id": project_id,
                            "resource_type": payload.get("resource_type", "vm"),
                            "requested_cpu": payload.get("cpu"),
                            "requested_memory_gb": payload.get("memory_gb"),
                            "requested_count": payload.get("count") or 1,
                        },
                        checks,
                        errors,
                        draft_index=draft_index,
                    )
                )
            elif draft["type"] == "deploy":
                tasks.append(
                    _call(
                        client,
                        "query_deployment",
                        {
                            "actor": actor,
                            "project_id": project_id,
                            "service_name": payload.get("service_name"),
                            "env": payload.get("env"),
                        },
                        checks,
                        errors,
                        draft_index=draft_index,
                    )
                )
            elif draft["type"] == "permission":
                tasks.append(
                    _gather_permission(
                        client,
                        actor=actor,
                        project_id=project_id,
                        draft=draft,
                        checks=checks,
                        errors=errors,
                        draft_index=draft_index,
                    )
                )
        if tasks:
            await asyncio.gather(*tasks)
        logger.info(
            "agent.gather_done",
            extra={"event": "gather", "status": len(checks), "task_id": state.get("task_id")},
        )
        return {"tool_context": {"checks": checks, "errors": errors}}

    return gather
