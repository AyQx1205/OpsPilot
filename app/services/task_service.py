"""任务状态落库：把图的一次运行结果映射回 `tasks` / `task_events`。

`run_task` 在每次图运行（含中断与恢复）结束后调用这里，因此 Web 接口、
脚本与 Celery 任务看到的是同一套状态口径。

OPS-004 起：
1. 写入必须携带 `lease_token`；租约已失效的旧 Worker 抛 `LeaseLost` 且零写入；
2. `action` / `action_version` 持久化下一次动作，投影完成后回到 `idle` 并递增版本；
3. clarify 中断生成一次性 `resume_token`，防止上一轮的迟到补充污染下一轮；
4. 任务终态与申请/执行台账在同一事务内完成收尾，且区分“结果不确定（unknown）”，
   不把可能已提交的副作用误写为 failed。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.db.models.enums import (
    ExecutionStatus,
    RequestStatus,
    TaskEventType,
    TaskStatus,
)
from app.db.models.workflow import Task, TaskEvent
from app.db.repositories.workflow import (
    ExecutionRepository,
    OpRequestRepository,
    TaskRepository,
    mark_request_status,
)
from app.services.lease_service import (
    ACTION_IDLE,
    LeaseLost,
)

logger = logging.getLogger(__name__)

INTERRUPT_TO_STATUS: dict[str, TaskStatus] = {
    "clarify": TaskStatus.WAITING_INPUT,
    "approval": TaskStatus.WAITING_APPROVAL,
}
INTERRUPT_TO_NODE: dict[str, str] = {"clarify": "clarify", "approval": "approve"}

# 终态不可被后续图结果覆盖：防止并发恢复/兜底失败后又被旧结果改写
TERMINAL_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
)

# 允许被终态收尾的申请单状态
_OPEN_REQUEST_STATUSES: tuple[RequestStatus, ...] = (
    RequestStatus.PENDING_APPROVAL,
    RequestStatus.APPROVED,
    RequestStatus.EXECUTING,
)


def extract_interrupt(result: dict[str, Any]) -> dict[str, Any] | None:
    """从图执行结果里取出中断载荷（澄清或审批）。"""
    raw = result.get("__interrupt__")
    if not raw:
        return None
    first = raw[0] if isinstance(raw, (list, tuple)) else raw
    value = getattr(first, "value", None)
    return value if isinstance(value, dict) else None


def _last_error(result: dict[str, Any]) -> dict[str, Any] | None:
    errors = result.get("errors") or []
    return errors[-1] if errors and isinstance(errors[-1], dict) else None


def _check_lease(task: Task, lease_token: str | None) -> None:
    if lease_token is None:
        return
    if task.lease_token != lease_token:
        raise LeaseLost(str(task.id))
    if task.lease_expires_at is not None and task.lease_expires_at < clock.now():
        raise LeaseLost(str(task.id), "任务租约已过期，拒绝写入")


async def _finalize_related(
    session: AsyncSession, task: Task, *, status: TaskStatus, now: datetime
) -> None:
    """任务终态与申请/执行台账同事务收尾。

    - 已成功执行的申请保持 succeeded（真实副作用不会被伪装回滚）；
    - 结果不确定（unknown）的执行保持申请为 executing，等待人工核对；
    - 其余已审批/执行中的申请按任务终态收尾（succeeded 或 failed）。
    """
    executions = list(await ExecutionRepository(session).list_by_task(task.id))
    succeeded = {
        item.request_id
        for item in executions
        if item.status == ExecutionStatus.SUCCEEDED and item.request_id is not None
    }
    uncertain = {
        item.request_id
        for item in executions
        if item.status == ExecutionStatus.UNKNOWN and item.request_id is not None
    }

    for request in await OpRequestRepository(session).list_by_task(task.id):
        current = RequestStatus(request.status)
        if current not in _OPEN_REQUEST_STATUSES:
            continue
        if status == TaskStatus.SUCCEEDED or request.id in succeeded:
            target = RequestStatus.SUCCEEDED
        elif request.id in uncertain:
            # 结果不确定：保留 executing，不把可能已提交的副作用标为失败
            continue
        else:
            target = RequestStatus.FAILED
        await mark_request_status(
            session,
            [request.id],
            target,
            now=now,
            expected=_OPEN_REQUEST_STATUSES,
        )

    for execution in executions:
        if execution.status != ExecutionStatus.RUNNING:
            continue
        if status == TaskStatus.SUCCEEDED:
            execution.status = ExecutionStatus.SUCCEEDED
        elif task.error_code == "EXECUTION_UNKNOWN":
            execution.status = ExecutionStatus.UNKNOWN
        else:
            execution.status = ExecutionStatus.FAILED
        execution.finished_at = execution.finished_at or now
    await session.flush()


async def apply_graph_result(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    result: dict[str, Any],
    lease_token: str | None = None,
) -> Task | None:
    """把一次运行结果写回任务行，并追加一条任务事件（受租约 fence 保护）。"""
    repository = TaskRepository(session)
    # 行锁保证"读状态 → 写结果"之间不被并发收尾覆盖
    task = await session.get(Task, task_id, with_for_update=True)
    if task is None:
        logger.warning(
            "task.result_without_task", extra={"event": "task", "task_id": str(task_id)}
        )
        return None
    _check_lease(task, lease_token)
    if task.status in TERMINAL_STATUSES:
        logger.warning(
            "task.result_ignored_terminal",
            extra={
                "event": "task",
                "task_id": str(task_id),
                "status": task.status.value,
            },
        )
        return task

    now = clock.now()
    if task.started_at is None:
        task.started_at = now

    interrupt = extract_interrupt(result)
    if interrupt is not None:
        interrupt_type = str(interrupt.get("type") or "")
        pending = dict(interrupt)
        if interrupt_type == "clarify":
            # 每轮澄清生成一次性 token；上一轮的 token 立即失效
            pending["resume_token"] = uuid.uuid4().hex
            task.clarify_token = pending["resume_token"]
            task.clarify_input = None
        else:
            task.clarify_token = None
            task.clarify_input = None
        task.status = INTERRUPT_TO_STATUS.get(interrupt_type, TaskStatus.RUNNING)
        task.current_node = INTERRUPT_TO_NODE.get(interrupt_type)
        task.pending = pending
    else:
        status = str(result.get("status") or TaskStatus.FAILED.value)
        try:
            task.status = TaskStatus(status)
        except ValueError:
            task.status = TaskStatus.FAILED
        task.current_node = "finalize"
        task.pending = {}
        task.finished_at = now
        task.result = {
            "final_answer": result.get("final_answer"),
            "request_nos": result.get("request_nos") or [],
            "request_ids": result.get("request_ids") or [],
            "verified": result.get("verified"),
            "policy": result.get("policy") or {},
        }
        error = _last_error(result)
        task.error_code = str(error.get("code"))[:64] if error else None
        task.error_message = str(error.get("message")) if error else None
        await _finalize_related(session, task, status=task.status, now=now)

    # 本次投影消费掉当前 action：任何携带旧版本号的重复投递都会变成迟到消息
    task.action = ACTION_IDLE
    task.action_version = int(task.action_version) + 1
    task.clarify_input = None
    task.lease_owner = None
    task.lease_token = None
    task.lease_expires_at = None

    if result.get("intent"):
        task.intent = str(result["intent"])[:32]
    if isinstance(result.get("slots"), dict):
        task.slots = dict(result["slots"])

    event_type = TaskEventType.INTERRUPT if interrupt is not None else TaskEventType.DONE
    session.add(
        TaskEvent(
            task_id=task.id,
            seq=await repository.next_event_seq(task.id),
            node=task.current_node,
            event_type=event_type,
            payload={"status": task.status.value, "pending": task.pending},
        )
    )
    await session.flush()
    return task


async def mark_task_failed_fenced(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    code: str,
    message: str,
    lease_token: str,
) -> Task | None:
    """兜底失败收尾：同样受租约 fence 保护，旧 Worker 不得改写任务。"""
    task = await session.get(Task, task_id, with_for_update=True)
    if task is None:
        return None
    _check_lease(task, lease_token)
    if task.status in TERMINAL_STATUSES:
        return task
    now = clock.now()
    task.status = TaskStatus.FAILED
    task.error_code = code[:64]
    task.error_message = message
    task.pending = {}
    task.finished_at = now
    task.action = ACTION_IDLE
    task.action_version = int(task.action_version) + 1
    task.lease_owner = None
    task.lease_token = None
    task.lease_expires_at = None
    await _finalize_related(session, task, status=TaskStatus.FAILED, now=now)
    repository = TaskRepository(session)
    session.add(
        TaskEvent(
            task_id=task.id,
            seq=await repository.next_event_seq(task.id),
            node=task.current_node or "finalize",
            event_type=TaskEventType.ERROR,
            payload={"code": code, "message": message},
        )
    )
    await session.flush()
    return task


def resolve_task_uuid(task_id: str) -> uuid.UUID:
    return uuid.UUID(str(task_id))
