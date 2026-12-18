"""工作流触发方式：inline（BackgroundTasks）与 celery（投递到 worker）。

阶段六用 BackgroundTasks 打通链路；阶段七把触发点收口到这里，
由 `TASK_TRIGGER` 决定实际执行者，节点与图完全不需要改动。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import BackgroundTasks

from app.agent.runner import (
    APPROVAL_RESUME_SIGNAL,
    SkippableDelivery,
    resume_with_approval,
    resume_with_clarification,
    run_task,
)
from app.core import clock
from app.core.compat import run_with_compatible_loop
from app.core.config import Settings, TaskTrigger
from app.core.errors import ConflictError, ServiceUnavailableError
from app.db.models.enums import TaskEventType, TaskStatus
from app.db.models.workflow import Task, TaskEvent
from app.db.repositories.workflow import TaskRepository
from app.db.session import Database

logger = logging.getLogger(__name__)

TERMINAL_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
)


def _is_task_locked(exc: BaseException) -> bool:
    """锁冲突代表"有执行者正在跑"，不能据此把任务判为终态。"""
    return isinstance(exc, ConflictError) and exc.code == "TASK_LOCKED"


def _log_skipped(kind: str, task_id: str, code: str) -> None:
    """失效/重复/迟到投递：结构化告警后确认消息，不改变任何业务状态。"""
    logger.warning(
        f"dispatch.{kind}_skipped",
        extra={"event": "task", "task_id": task_id, "error_code": code},
    )


async def mark_task_failed(
    settings: Settings, task_id: str, code: str, message: str
) -> None:
    """把任务置为 failed（行锁 + 终态短路），并补 finished_at 与 ERROR 事件。"""
    database = Database(settings)
    try:
        async with database.session() as session:
            task = await session.get(Task, uuid.UUID(task_id), with_for_update=True)
            if task is None or task.status in TERMINAL_STATUSES:
                return
            now = clock.now()
            task.status = TaskStatus.FAILED
            task.error_code = code[:64]
            task.error_message = message
            task.pending = {}
            task.finished_at = now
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
    except Exception:
        logger.exception(
            "dispatch.mark_failed_error", extra={"event": "task", "task_id": task_id}
        )
    finally:
        await database.dispose()


async def run_inline(task_id: str, settings: Settings) -> None:
    try:
        await run_with_compatible_loop(lambda: run_task(task_id, settings=settings))
    except SkippableDelivery as exc:
        _log_skipped("run", task_id, exc.code)
        return
    except Exception as exc:
        if _is_task_locked(exc):
            logger.warning(
                "dispatch.run_locked", extra={"event": "task", "task_id": task_id}
            )
            return
        logger.exception("dispatch.run_failed", extra={"event": "task", "task_id": task_id})
        await mark_task_failed(settings, task_id, "WORKFLOW_ERROR", "工作流执行异常")


async def resume_inline(task_id: str, settings: Settings) -> None:
    try:
        await run_with_compatible_loop(
            lambda: resume_with_approval(task_id, settings=settings)
        )
    except SkippableDelivery as exc:
        _log_skipped("resume", task_id, exc.code)
        return
    except Exception as exc:
        if _is_task_locked(exc):
            logger.warning(
                "dispatch.resume_locked", extra={"event": "task", "task_id": task_id}
            )
            return
        logger.exception("dispatch.resume_failed", extra={"event": "task", "task_id": task_id})
        await mark_task_failed(settings, task_id, "RESUME_ERROR", "工作流恢复失败")


async def clarify_inline(
    task_id: str, values: dict[str, Any], settings: Settings
) -> None:
    try:
        await run_with_compatible_loop(
            lambda: resume_with_clarification(task_id, dict(values), settings=settings)
        )
    except SkippableDelivery as exc:
        _log_skipped("clarify", task_id, exc.code)
        return
    except Exception as exc:
        if _is_task_locked(exc):
            logger.warning(
                "dispatch.clarify_locked", extra={"event": "task", "task_id": task_id}
            )
            return
        logger.exception("dispatch.clarify_failed", extra={"event": "task", "task_id": task_id})
        await mark_task_failed(settings, task_id, "CLARIFY_RESUME_ERROR", "补充参数后恢复失败")


def _enqueue(task: Any, *args: Any) -> None:
    try:
        task.delay(*args)
    except Exception as exc:
        logger.error(
            "dispatch.celery_unavailable",
            extra={"event": "task", "error_code": type(exc).__name__},
        )
        raise ServiceUnavailableError(
            "Celery broker 不可用，任务未投递", code="BROKER_UNAVAILABLE"
        ) from exc


def enqueue_run(task_id: str, settings: Settings, background: BackgroundTasks) -> str:
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(run_workflow, task_id, None)
        return TaskTrigger.CELERY.value
    background.add_task(run_inline, task_id, settings)
    return TaskTrigger.INLINE.value


def enqueue_resume(
    task_id: str,
    settings: Settings,
    background: BackgroundTasks,
) -> str:
    """只投递"审批决定已落库，请恢复"的固定信号：队列不能授予审批权限。"""
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(run_workflow, task_id, dict(APPROVAL_RESUME_SIGNAL))
        return TaskTrigger.CELERY.value
    background.add_task(resume_inline, task_id, settings)
    return TaskTrigger.INLINE.value


def enqueue_clarify(
    task_id: str,
    values: dict[str, Any],
    settings: Settings,
    background: BackgroundTasks,
) -> str:
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(run_workflow, task_id, {"values": values})
        return TaskTrigger.CELERY.value
    background.add_task(clarify_inline, task_id, values, settings)
    return TaskTrigger.INLINE.value
