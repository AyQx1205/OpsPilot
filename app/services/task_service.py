"""任务状态落库：把图的一次运行结果映射回 `tasks` / `task_events`。

`run_task` 在每次图运行（含中断与恢复）结束后调用这里，因此 Web 接口、
脚本与阶段七的 Celery 任务看到的是同一套状态口径。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.db.models.enums import TaskEventType, TaskStatus
from app.db.models.workflow import Task, TaskEvent
from app.db.repositories.workflow import TaskRepository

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


async def apply_graph_result(
    session: AsyncSession, *, task_id: uuid.UUID, result: dict[str, Any]
) -> Task | None:
    """把一次运行结果写回任务行，并追加一条任务事件。"""
    repository = TaskRepository(session)
    # 行锁保证"读状态 → 写结果"之间不被并发收尾覆盖
    task = await session.get(Task, task_id, with_for_update=True)
    if task is None:
        logger.warning(
            "task.result_without_task", extra={"event": "task", "task_id": str(task_id)}
        )
        return None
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
        task.status = INTERRUPT_TO_STATUS.get(interrupt_type, TaskStatus.RUNNING)
        task.current_node = INTERRUPT_TO_NODE.get(interrupt_type)
        task.pending = dict(interrupt)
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


def resolve_task_uuid(task_id: str) -> uuid.UUID:
    return uuid.UUID(str(task_id))
