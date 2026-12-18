"""工作流执行入口。

阶段三由脚本/测试直接调用；阶段六由 FastAPI 的 BackgroundTasks 调用；
阶段七由 Celery 任务调用同一函数，图与节点不改。

每次调用使用独立的 checkpointer 与连接生命周期，保证进程重启后仍能按
thread_id 续跑，也避免跨事件循环复用连接。图运行结束后由
`task_service.apply_graph_result` 把状态写回 `tasks` / `task_events`。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from app.agent.graph import build_graph
from app.agent.llm import build_llm_client
from app.agent.state import OpsState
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
from app.services import workflow_service as wf
from app.services.lock_service import optional_task_lock
from app.services.task_service import apply_graph_result, extract_interrupt

logger = logging.getLogger(__name__)

# 进程级共享检索栈：BM25 只读、Milvus 客户端支持跨线程读，可在任务间复用
_shared_retriever: HybridRetriever | None = None
_shared_retriever_key: tuple[Any, ...] | None = None
_shared_retriever_lock = threading.Lock()


def _retriever_key(settings: Settings) -> tuple[Any, ...]:
    return (
        settings.vector_db_uri,
        settings.vector_db_collection,
        settings.embedding_mode.value,
        settings.embedding_model,
        settings.embedding_dim,
    )


def _build_shared_retriever(settings: Settings) -> HybridRetriever:
    global _shared_retriever, _shared_retriever_key
    key = _retriever_key(settings)
    with _shared_retriever_lock:
        if _shared_retriever is None or _shared_retriever_key != key:
            _shared_retriever = HybridRetriever.from_settings(settings)
            _shared_retriever_key = key
        return _shared_retriever


async def get_shared_retriever(settings: Settings) -> HybridRetriever:
    """获取进程级检索栈；首次构建放到线程，避免阻塞事件循环。"""
    if _shared_retriever is not None and _shared_retriever_key == _retriever_key(settings):
        return _shared_retriever
    return await asyncio.to_thread(_build_shared_retriever, settings)


def reset_shared_retriever() -> None:
    """测试/进程退出时释放共享检索栈。"""
    global _shared_retriever, _shared_retriever_key
    with _shared_retriever_lock:
        retriever = _shared_retriever
        _shared_retriever = None
        _shared_retriever_key = None
    if retriever is not None:
        retriever.close()


# 审批恢复只允许固定唤醒信号：决定本身必须已经由领域命令写入数据库
APPROVAL_RESUME_KEY = "approval_resume"
APPROVAL_RESUME_SIGNAL: dict[str, Any] = {APPROVAL_RESUME_KEY: True}
# 旧格式（携带决定内容）的字段：出现即拒绝，避免"队列即授权"的兼容后门
LEGACY_APPROVAL_FIELDS: frozenset[str] = frozenset(
    {"decision", "approver_id", "comment", "decided_at"}
)


class SkippableDelivery(Exception):
    """可安全忽略的失效投递：确认消息、记录告警，但不得改变任务与审批状态。

    具体原因由子类的 `code` 表达；`task_dispatch` / `worker` 只对这个标记基类
    做跳过处理，其余异常仍按真正的执行失败收尾。
    """

    code: str = "DELIVERY_SKIPPED"


class TaskNotFound(SkippableDelivery, NotFoundError):
    """消息里的任务不存在（已删除或投递串号）。"""


class TaskAlreadyStarted(SkippableDelivery, ConflictError):
    """重复的初始投递：任务已离开 queued/running，不能再从头发起。"""


class TaskNotResumable(SkippableDelivery, ConflictError):
    """恢复与任务当前状态/待恢复中断类型不匹配（重复或迟到的恢复）。"""


class ResumeSignalInvalid(SkippableDelivery, BadRequestError):
    """恢复信号格式非法（含已废弃的携带决定的旧格式）。"""


class ApprovalNotResolved(SkippableDelivery, ConflictError):
    """数据库里还没有完整、一致的审批决定，不能恢复审批节点。"""


# 恢复入参键 -> (任务必须处于的状态, 待恢复中断类型)
RESUME_EXPECTATIONS: dict[str, tuple[TaskStatus, str]] = {
    APPROVAL_RESUME_KEY: (TaskStatus.WAITING_APPROVAL, "approval"),
    "values": (TaskStatus.WAITING_INPUT, "clarify"),
}


def _resume_expectation(resume_value: dict[str, Any]) -> tuple[TaskStatus, str]:
    """校验恢复信号形状并返回它应恢复的中断；任何多余/旧格式字段都拒绝。"""
    if not isinstance(resume_value, dict) or not resume_value:
        raise ResumeSignalInvalid(
            "恢复参数必须是非空对象",
            code="RESUME_SIGNAL_INVALID",
        )
    if APPROVAL_RESUME_KEY in resume_value:
        # 审批恢复信号必须是固定、唯一的标记：不允许夹带决定内容
        if resume_value != APPROVAL_RESUME_SIGNAL:
            raise ResumeSignalInvalid(
                "审批恢复信号只允许 {\"approval_resume\": true}，不得携带审批决定",
                code="RESUME_SIGNAL_INVALID",
            )
        return RESUME_EXPECTATIONS[APPROVAL_RESUME_KEY]
    if "values" in resume_value:
        if set(resume_value) != {"values"}:
            raise ResumeSignalInvalid(
                "澄清恢复信号只允许 {\"values\": {...}}，不得携带其他字段",
                code="RESUME_SIGNAL_INVALID",
            )
        return RESUME_EXPECTATIONS["values"]
    if LEGACY_APPROVAL_FIELDS & set(resume_value):
        raise ResumeSignalInvalid(
            "审批决定必须通过领域命令写入数据库；旧格式恢复消息已不再被接受",
            code="RESUME_DECISION_NOT_ACCEPTED",
        )
    raise ResumeSignalInvalid(
        "恢复参数必须包含 approval_resume 或 values",
        code="RESUME_SIGNAL_INVALID",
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
                raise TaskNotFound(f"任务 {task_id} 不存在", code="TASK_NOT_FOUND")
            if resume_value is None:
                if task.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING):
                    raise TaskAlreadyStarted(
                        f"任务 {task_id} 当前状态为 {task.status}，不能重新执行",
                        code="TASK_ALREADY_STARTED",
                        details={"status": task.status.value},
                    )
            else:
                # 恢复必须与"当前状态 + 待恢复中断类型"同时匹配，防止用错动作恢复
                expected_status, expected_type = _resume_expectation(resume_value)
                pending_type = str((task.pending or {}).get("type") or "")
                if task.status is not expected_status or pending_type != expected_type:
                    raise TaskNotResumable(
                        f"任务 {task_id} 当前状态为 {task.status.value}，"
                        f"待恢复中断为 {pending_type or '无'}，不能按 {expected_type} 恢复",
                        code="TASK_NOT_RESUMABLE",
                        details={
                            "status": task.status.value,
                            "pending_type": pending_type or None,
                            "expected_type": expected_type,
                        },
                    )
                if expected_type == "approval":
                    # 把信号交给图之前先确认数据库里已有完整、一致的审批决定
                    resolution, reason = await wf.resolve_task_approvals(
                        session, task_id=task_uuid
                    )
                    if resolution is None:
                        raise ApprovalNotResolved(
                            f"审批决定尚未完整落库（{reason}），不能恢复工作流",
                            code="APPROVAL_NOT_RESOLVED",
                            details={"reason": reason},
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

    owned_client = tool_client is None
    rag = retriever or await get_shared_retriever(resolved)
    task_user_id = initial.get("user_id")
    client = tool_client or MCPToolClient.from_settings(
        resolved, user_id=task_user_id if isinstance(task_user_id, int) else None
    )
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
                try:
                    result = dict(await graph.ainvoke(payload, config))
                except wf.ApprovalResolutionUnavailable as exc:
                    # 图内的审批节点同样是 fail-closed：决定缺失/不一致时不继续执行，
                    # 交给调用方按"可忽略投递"处理，而不是把等待中的任务判为失败
                    raise ApprovalNotResolved(exc.message, code=exc.code) from exc
            async with graph_database.session() as session:
                await apply_graph_result(session, task_id=task_uuid, result=result)
    finally:
        # 共享检索栈由进程持有，不在单次任务结束时关闭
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
    task_id: str, *, settings: Settings | None = None
) -> dict[str, Any]:
    """审批决定已落库后恢复工作流：只发固定唤醒信号，不携带任何决定内容。"""
    return await run_task(task_id, dict(APPROVAL_RESUME_SIGNAL), settings=settings)
