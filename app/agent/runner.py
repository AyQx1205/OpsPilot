"""工作流执行入口。

阶段三由脚本/测试直接调用；阶段六由 FastAPI 的 BackgroundTasks 调用；
阶段七由 Celery 任务调用同一函数，图与节点不改。

每次调用使用独立的 checkpointer 与连接生命周期，保证进程重启后仍能按
thread_id 续跑，也避免跨事件循环复用连接。图运行结束后由
`task_service.apply_graph_result` 把状态写回 `tasks` / `task_events`。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from app.agent.graph import build_graph
from app.agent.llm import build_llm_client
from app.agent.state import OpsState
from app.core import clock
from app.core.config import Settings, get_settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.redis import RedisClient
from app.db.checkpoint import postgres_checkpointer
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.session import Database
from app.mcp.client.manager import MCPToolClient
from app.observability.tracing import build_observation, trace_metadata
from app.rag.retriever import HybridRetriever
from app.services.lock_service import optional_task_lock
from app.services.task_service import apply_graph_result, extract_interrupt

logger = logging.getLogger(__name__)

RESUMABLE_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.WAITING_INPUT,
    TaskStatus.WAITING_APPROVAL,
    TaskStatus.RUNNING,
)


def build_initial_state(task: Task) -> OpsState:
    return {
        "task_id": str(task.id),
        "user_id": task.user_id,
        "project_id": task.project_id,
        "raw_input": task.input_text,
        "slots": dict(task.slots or {}),
        "clarify_rounds": 0,
        "attempt": 0,
        "step_results": [],
        "errors": [],
    }


def pending_interrupt(result: dict[str, Any]) -> dict[str, Any] | None:
    """从图执行结果里取出中断载荷（若是审批/澄清中断）。"""
    return extract_interrupt(result)


async def run_task(
    task_id: str,
    resume_value: dict[str, Any] | None = None,
    *,
    settings: Settings | None = None,
    tool_client: Any = None,
    retriever: HybridRetriever | None = None,
) -> dict[str, Any]:
    """执行或恢复一次任务工作流，返回图最终状态。"""
    resolved = settings or get_settings()
    try:
        task_uuid = uuid.UUID(task_id)
    except ValueError as exc:
        raise BadRequestError(f"task_id 不是合法 UUID：{task_id}") from exc

    database = Database(resolved)
    try:
        async with database.session() as session:
            task = await session.get(Task, task_uuid)
            if task is None:
                raise NotFoundError(f"任务 {task_id} 不存在")
            if resume_value is None:
                if task.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING):
                    raise BadRequestError(
                        f"任务 {task_id} 当前状态为 {task.status}，不能重新执行"
                    )
            elif task.status not in RESUMABLE_STATUSES:
                raise ConflictError(
                    f"任务 {task_id} 当前状态为 {task.status.value}，不能恢复执行",
                    code="TASK_NOT_RESUMABLE",
                    details={"status": task.status.value},
                )
            initial = build_initial_state(task)
    finally:
        await database.dispose()

    llm = build_llm_client(resolved)
    observation = build_observation(resolved)
    config: RunnableConfig = {
        "configurable": {"thread_id": task_id},
        "recursion_limit": resolved.agent_recursion_limit,
        "callbacks": observation.callbacks,
        "metadata": trace_metadata(
            task_id=task_id,
            user_id=int(initial.get("user_id") or 0),
            project_id=initial.get("project_id"),
        ),
        "run_name": f"opspilot.task.{task_id[:8]}",
    }
    payload: Any = Command(resume=resume_value) if resume_value is not None else initial

    owned_retriever = retriever is None
    owned_client = tool_client is None
    rag = retriever or HybridRetriever.from_settings(resolved)
    client = tool_client or MCPToolClient.from_settings(resolved)
    graph_database = Database(resolved)
    lock_redis = RedisClient(resolved)
    try:
        # 任务级互斥：同一任务同一时刻只允许一个执行者（Redis 不可用时降级放行）
        async with optional_task_lock(
            lock_redis, task_id, ttl_seconds=resolved.task_lock_ttl_seconds
        ) as acquired:
            if not acquired:
                raise ConflictError(
                    f"任务 {task_id} 正在执行中，请稍后重试",
                    code="TASK_LOCKED",
                    details={"task_id": task_id},
                )
            async with postgres_checkpointer(resolved) as checkpointer:
                graph = build_graph(
                    llm=llm,
                    checkpointer=checkpointer,
                    max_clarify_rounds=resolved.max_clarify_rounds,
                    retriever=rag,
                    tool_client=client,
                    session_factory=graph_database.session_factory,
                    settings=resolved,
                )
                result = dict(await graph.ainvoke(payload, config))
            async with graph_database.session() as session:
                await apply_graph_result(session, task_id=task_uuid, result=result)
    finally:
        if owned_retriever:
            rag.close()
        if owned_client:
            await client.close()
        await graph_database.dispose()
        await lock_redis.close()
        observation.flush()

    interrupt_payload = pending_interrupt(result)
    logger.info(
        "agent.run_finished",
        extra={
            "event": "run_finished",
            "task_id": task_id,
            "tool": interrupt_payload.get("type") if interrupt_payload else None,
            "status": result.get("status"),
        },
    )
    return result


async def resume_with_clarification(
    task_id: str, values: dict[str, Any], *, settings: Settings | None = None
) -> dict[str, Any]:
    """用户补充参数后恢复工作流。"""
    if not values:
        raise BadRequestError("补充内容不能为空")
    return await run_task(task_id, {"values": values}, settings=settings)


async def resume_with_approval(
    task_id: str,
    decision: str,
    *,
    approver_id: int,
    comment: str = "",
    settings: Settings | None = None,
) -> dict[str, Any]:
    """审批决策后恢复工作流。"""
    if decision not in {"approved", "rejected", "timeout"}:
        raise BadRequestError(f"非法审批决策：{decision}")
    return await run_task(
        task_id,
        {
            "decision": decision,
            "approver_id": approver_id,
            "comment": comment,
            "decided_at": clock.now().isoformat(),
        },
        settings=settings,
    )
