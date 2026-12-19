"""工作流执行入口。

执行互斥与一致性（OPS-004）：
1. 同一任务在 PostgreSQL 上持有 session 级 advisory lock，图执行全程不释放；
   Worker 崩溃连接断开时自动释放；
2. `tasks` 上的租约（owner/token/expiry）通过原子 UPDATE 抢占，并按 TTL/3 心跳续租；
3. 所有结果写入都带 `lease_token` 做 fencing：旧 Worker 抛 `LeaseLost`，零写入；
4. 队列消息只携带 `task_id` 与 `action_version`；实际动作由数据库中的 `tasks.action`
   决定（run / clarify_resume / approval_resume）；
5. 接管前先读 checkpoint：图已完成但任务未投影时直接幂等投影，不重复执行图。
"""

from __future__ import annotations

import asyncio
import contextlib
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
from app.db.checkpoint import postgres_checkpointer
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.session import Database
from app.mcp.client.manager import MCPToolClient
from app.observability.tracing import build_observation, trace_metadata
from app.rag.retriever import HybridRetriever
from app.services import lease_service as lease
from app.services import workflow_service as wf
from app.services.task_service import (
    apply_graph_result,
    extract_interrupt,
    mark_task_failed_fenced,
)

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
    """可安全忽略的失效投递：确认消息、记录告警，但不得改变任务与审批状态。"""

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


class StaleAction(SkippableDelivery, ConflictError):
    """消息的 action_version 落后于数据库（重复/迟到的队列消息）。"""


class LeaseHeld(SkippableDelivery, ConflictError):
    """任务租约仍由其他 Worker 持有（存活或尚未过期）。"""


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


async def _renew_loop(
    session_factory: Any, *, task_id: uuid.UUID, token: str, ttl: int, stop: asyncio.Event
) -> None:
    interval = max(1.0, ttl / 3)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            async with session_factory() as session:
                renewed = await lease.renew_task_lease(
                    session, task_id=task_id, token=token, ttl_seconds=ttl
                )
                await session.commit()
            if not renewed:
                logger.warning(
                    "lease.heartbeat_lost",
                    extra={"event": "lease", "task_id": str(task_id)},
                )
                return
        except Exception:
            # 续租失败不立即中止图执行：下一次心跳或写入 fencing 会兜底
            logger.warning(
                "lease.heartbeat_error",
                extra={"event": "lease", "task_id": str(task_id)},
            )


async def _snapshot(graph: Any, config: RunnableConfig) -> Any:
    """读取 checkpoint 快照；读取异常必须向上抛出，由调用方 fail-closed 处理。"""
    return await graph.aget_state(config)


class CheckpointMissing(SkippableDelivery, ConflictError):
    """恢复动作找不到可用 checkpoint：任务无法自动恢复。"""


class SnapshotUnavailable(SkippableDelivery):
    """暂时无法读取 checkpoint：不执行图、不判失败，租约回 queued 等待重试。"""

    code = "SNAPSHOT_UNAVAILABLE"


def _snapshot_values(snapshot: Any) -> dict[str, Any]:
    return dict(getattr(snapshot, "values", None) or {})


def _snapshot_interrupt(snapshot: Any) -> dict[str, Any] | None:
    interrupts = tuple(getattr(snapshot, "interrupts", None) or ())
    if not interrupts:
        return None
    value = getattr(interrupts[0], "value", None)
    return value if isinstance(value, dict) else {"type": ""}


def _pending_round(task: Task) -> int:
    try:
        return int((task.pending or {}).get("round") or 0)
    except (TypeError, ValueError):
        return 0


def _has_checkpoint(snapshot: Any) -> bool:
    if snapshot is None or getattr(snapshot, "created_at", None) is None:
        return False
    return bool(
        _snapshot_values(snapshot)
        or tuple(getattr(snapshot, "next", None) or ())
        or tuple(getattr(snapshot, "interrupts", None) or ())
    )


def decide_recovery(
    *,
    action: str,
    task: Task,
    snapshot: Any,
    clarify_input: dict[str, Any],
    initial: OpsState,
) -> tuple[str, Any]:
    """根据 checkpoint 决定本次是 resume / continue / project。

    返回 `(mode, payload)`：
    - `resume`：把 payload（Command）交给图，表示仍在原中断上恢复；
    - `continue`：resume 已被消费、图在后续节点，用 None 继续；
    - `project`：图已完成或已产生新中断，payload 是要投影的状态，不再执行图。

    旧输入保护：clarify 只有 checkpoint 中断轮次与 Task pending 轮次一致时才发送；
    中断已推进到下一轮或变成其它中断时直接投影，绝不把旧补充用于新一轮。
    """
    if not _has_checkpoint(snapshot):
        if action == lease.ACTION_RUN:
            return "resume", initial
        raise CheckpointMissing(
            f"任务 {task.id} 缺少可恢复的图检查点",
            code="CHECKPOINT_MISSING",
        )

    values = _snapshot_values(snapshot)
    next_nodes = tuple(getattr(snapshot, "next", None) or ())
    interrupt = _snapshot_interrupt(snapshot)

    if action == lease.ACTION_RUN:
        if interrupt is not None:
            return "project", {**values, "__interrupt__": list(snapshot.interrupts)}
        if next_nodes:
            return "continue", None
        return "project", values

    expected_type = (
        "approval" if action == lease.ACTION_APPROVAL_RESUME else "clarify"
    )
    if interrupt is not None:
        same_interrupt = str(interrupt.get("type") or "") == expected_type
        if same_interrupt and expected_type == "clarify":
            # 轮次不一致说明已进入下一轮澄清：旧补充必须失效
            same_interrupt = int(interrupt.get("round") or 0) == _pending_round(task)
        if same_interrupt:
            resume_value: dict[str, Any] = (
                dict(APPROVAL_RESUME_SIGNAL)
                if expected_type == "approval"
                else {"values": clarify_input}
            )
            return "resume", Command(resume=resume_value)
        return "project", {**values, "__interrupt__": list(snapshot.interrupts)}

    if next_nodes:
        # resume 已被消费、图在后续节点：以 None 继续，不重复发送 Command(resume)
        return "continue", None
    return "project", values


def _resume_expectation(action: str) -> tuple[TaskStatus, str]:
    if action == lease.ACTION_APPROVAL_RESUME:
        return TaskStatus.QUEUED, "approval"
    if action == lease.ACTION_CLARIFY_RESUME:
        return TaskStatus.QUEUED, "clarify"
    raise BadRequestError(f"未知任务动作：{action}")


async def run_task(
    task_id: str,
    *,
    action_version: int | None = None,
    settings: Settings | None = None,
    tool_client: Any = None,
    retriever: HybridRetriever | None = None,
) -> dict[str, Any]:
    """执行或恢复一次任务工作流，返回图最终状态。

    `action_version` 为空时（脚本/测试直接调用）接受数据库当前动作；
    来自队列的调用必须携带版本号，版本落后直接跳过。
    """
    resolved = settings or get_settings()
    try:
        task_uuid = uuid.UUID(task_id)
    except ValueError as exc:
        raise BadRequestError(f"task_id 不是合法 UUID：{task_id}") from exc

    database = Database(resolved)
    async with database.session() as session:
        task = await session.get(Task, task_uuid)
        if task is None:
            raise TaskNotFound(f"任务 {task_id} 不存在", code="TASK_NOT_FOUND")

        if action_version is not None:
            if int(task.action_version) != int(action_version):
                raise StaleAction(
                    f"任务 {task_id} 的动作版本已变为 {task.action_version}，"
                    f"消息版本 {action_version} 已过期",
                    code="TASK_ACTION_STALE",
                    details={
                        "expected": int(task.action_version),
                        "received": int(action_version),
                    },
                )
            if task.action == lease.ACTION_IDLE:
                raise StaleAction(
                    f"任务 {task_id} 的动作已被消费，忽略重复唤醒",
                    code="TASK_ACTION_STALE",
                )

        # 老数据/直接调用：action 仍为 idle 时按初始 run 处理
        action = task.action if task.action in lease.VALID_ACTIONS else lease.ACTION_RUN
        if action == lease.ACTION_IDLE:
            action = lease.ACTION_RUN

        if action == lease.ACTION_RUN:
            if task.status is not TaskStatus.QUEUED:
                raise TaskAlreadyStarted(
                    f"任务 {task_id} 当前状态为 {task.status}，不能重新执行",
                    code="TASK_ALREADY_STARTED",
                    details={"status": task.status.value},
                )
        else:
            expected_status, expected_type = _resume_expectation(action)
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
            if action == lease.ACTION_APPROVAL_RESUME:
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
        clarify_input = dict(task.clarify_input or {})
        expected_action = action
        expected_version = int(task.action_version)
        if action == lease.ACTION_RUN and task.action == lease.ACTION_IDLE:
            # 脚本/历史数据直接调用 run_task（无 action）：规范化为初始 run 动作
            task.action = lease.ACTION_RUN
            task.action_version = expected_version + 1
            await session.flush()
            expected_version = int(task.action_version)

    if action == lease.ACTION_CLARIFY_RESUME and not clarify_input:
        raise TaskNotResumable(
            f"任务 {task_id} 缺少已接受的补充参数，不能恢复",
            code="TASK_NOT_RESUMABLE",
        )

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

    owned_client = tool_client is None
    rag = retriever or await get_shared_retriever(resolved)
    task_user_id = initial.get("user_id")
    client = tool_client or MCPToolClient.from_settings(
        resolved, user_id=task_user_id if isinstance(task_user_id, int) else None
    )
    graph_database = Database(resolved)
    ttl = resolved.task_lease_ttl_seconds
    lease_owner = lease.default_owner()
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task[None] | None = None
    claimed: lease.TaskLease | None = None
    try:
        async with lease.task_advisory_lock(database, task_uuid) as locked:
            if not locked:
                raise ConflictError(
                    f"任务 {task_id} 正在由其他执行者处理",
                    code="TASK_LOCKED",
                    details={"task_id": task_id},
                )
            async with graph_database.session() as session:
                claimed = await lease.claim_task_lease(
                    session,
                    task_id=task_uuid,
                    owner=lease_owner,
                    ttl_seconds=ttl,
                    expected_action=expected_action,
                    expected_version=expected_version,
                )
            if claimed is None:
                # 可能是版本已被新动作推进（旧消息）而不是租约冲突
                async with graph_database.session() as session:
                    current = await session.get(Task, task_uuid)
                if current is not None and int(current.action_version) != expected_version:
                    raise StaleAction(
                        f"任务 {task_id} 的动作版本已变为 {current.action_version}",
                        code="TASK_ACTION_STALE",
                    )
                raise LeaseHeld(
                    f"任务 {task_id} 的租约仍由其他 Worker 持有",
                    code="TASK_LEASE_HELD",
                )
            heartbeat_task = asyncio.create_task(
                _renew_loop(
                    graph_database.session_factory,
                    task_id=task_uuid,
                    token=claimed.token,
                    ttl=ttl,
                    stop=heartbeat_stop,
                )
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
                    snapshot = await _snapshot(graph, config)
                except Exception as exc:
                    # 读取失败不能当成"无 checkpoint"，更不能执行图/判失败
                    logger.warning(
                        "agent.checkpoint_read_failed",
                        extra={"event": "task", "task_id": task_id},
                    )
                    raise SnapshotUnavailable(
                        "checkpoint 读取失败，任务已放回队列等待重试"
                    ) from exc
                try:
                    mode, decision = decide_recovery(
                        action=action,
                        task=task,
                        snapshot=snapshot,
                        clarify_input=clarify_input,
                        initial=initial,
                    )
                except CheckpointMissing as exc:
                    # 恢复动作没有 checkpoint：明确不可自动恢复，fenced 失败收尾
                    async with graph_database.session() as session:
                        await mark_task_failed_fenced(
                            session,
                            task_id=task_uuid,
                            code=exc.code,
                            message=exc.message,
                            lease_token=claimed.token,
                        )
                    raise

                result: dict[str, Any] | None = None
                payload: Any
                if mode == "project":
                    # 图已完成或已产生新中断：直接幂等投影，不再发送旧 resume
                    result = decision
                    payload = None
                elif mode == "continue":
                    # resume 已被消费、图在后续节点：用 None 继续
                    payload = None
                else:
                    payload = decision

                if result is None:
                    lease_token_handle = lease.CURRENT_LEASE_TOKEN.set(claimed.token)
                    try:
                        try:
                            result = dict(await graph.ainvoke(payload, config))
                        except wf.ApprovalResolutionUnavailable as exc:
                            raise ApprovalNotResolved(exc.message, code=exc.code) from exc
                    finally:
                        lease.CURRENT_LEASE_TOKEN.reset(lease_token_handle)

            async with graph_database.session() as session:
                await apply_graph_result(
                    session,
                    task_id=task_uuid,
                    result=result,
                    lease_token=claimed.token,
                )
            return result
    except lease.LeaseLost:
        raise
    except SnapshotUnavailable:
        raise
    except SkippableDelivery:
        raise
    except Exception:
        # 未预期异常：在持有租约时做一次 fenced 失败收尾（旧 Worker 会被拒绝）
        if claimed is not None:
            try:
                async with graph_database.session() as session:
                    await mark_task_failed_fenced(
                        session,
                        task_id=task_uuid,
                        code="WORKFLOW_ERROR",
                        message="工作流执行异常",
                        lease_token=claimed.token,
                    )
            except lease.LeaseLost:
                logger.warning(
                    "agent.fenced_failure_skipped",
                    extra={"event": "task", "task_id": task_id},
                )
            except Exception:
                logger.exception(
                    "agent.fenced_failure_error",
                    extra={"event": "task", "task_id": task_id},
                )
        raise
    finally:
        heartbeat_stop.set()
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(BaseException):
                await heartbeat_task
        if claimed is not None:
            try:
                async with graph_database.session() as session:
                    # 未正常投影的 running 任务回退 queued；已投影/已终结则 no-op
                    await lease.abandon_task_lease(
                        session, task_id=task_uuid, token=claimed.token
                    )
            except Exception:
                logger.warning(
                    "lease.abandon_failed",
                    extra={"event": "lease", "task_id": task_id},
                )
        # 共享检索栈由进程持有，不在单次任务结束时关闭
        if owned_client:
            await client.close()
        await graph_database.dispose()
        await database.dispose()
        observation.flush()


async def resume_with_clarification(
    task_id: str,
    *,
    action_version: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """用户补充参数已由 API 原子接受后，恢复工作流。"""
    return await run_task(task_id, action_version=action_version, settings=settings)


async def resume_with_approval(
    task_id: str,
    *,
    action_version: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """审批决定已落库后恢复工作流：只发固定唤醒信号，不携带任何决定内容。"""
    return await run_task(task_id, action_version=action_version, settings=settings)
