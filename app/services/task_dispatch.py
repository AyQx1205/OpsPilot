"""工作流触发方式：inline（BackgroundTasks）与 celery（投递到 worker）。

阶段六用 BackgroundTasks 打通链路；阶段七把触发点收口到这里，
由 `TASK_TRIGGER` 决定实际执行者，节点与图完全不需要改动。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import BackgroundTasks

from app.agent.runner import resume_with_approval, resume_with_clarification, run_task
from app.core.compat import run_with_compatible_loop
from app.core.config import Settings, TaskTrigger
from app.core.errors import ServiceUnavailableError
from app.db.models.enums import TaskStatus
from app.db.repositories.workflow import TaskRepository
from app.db.session import Database

logger = logging.getLogger(__name__)


async def mark_task_failed(
    settings: Settings, task_id: str, code: str, message: str
) -> None:
    """把任务置为 failed（幂等：已终态则跳过），供触发/恢复失败时兜底。"""
    database = Database(settings)
    try:
        async with database.session() as session:
            task = await TaskRepository(session).get(uuid.UUID(task_id))
            if task is None or task.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED):
                return
            task.status = TaskStatus.FAILED
            task.error_code = code
            task.error_message = message
    except Exception:
        logger.exception(
            "dispatch.mark_failed_error", extra={"event": "task", "task_id": task_id}
        )
    finally:
        await database.dispose()


async def run_inline(task_id: str, settings: Settings) -> None:
    try:
        await run_with_compatible_loop(lambda: run_task(task_id, settings=settings))
    except Exception:
        logger.exception("dispatch.run_failed", extra={"event": "task", "task_id": task_id})
        await mark_task_failed(settings, task_id, "WORKFLOW_ERROR", "工作流执行异常")


async def resume_inline(
    task_id: str, decision: str, approver_id: int, comment: str, settings: Settings
) -> None:
    try:
        await run_with_compatible_loop(
            lambda: resume_with_approval(
                task_id, decision, approver_id=approver_id, comment=comment, settings=settings
            )
        )
    except Exception:
        logger.exception("dispatch.resume_failed", extra={"event": "task", "task_id": task_id})
        await mark_task_failed(settings, task_id, "RESUME_ERROR", "工作流恢复失败")


async def clarify_inline(
    task_id: str, values: dict[str, Any], settings: Settings
) -> None:
    try:
        await run_with_compatible_loop(
            lambda: resume_with_clarification(task_id, dict(values), settings=settings)
        )
    except Exception:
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
    decision: str,
    approver_id: int,
    comment: str,
    settings: Settings,
    background: BackgroundTasks,
) -> str:
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(
            run_workflow,
            task_id,
            {"decision": decision, "approver_id": approver_id, "comment": comment},
        )
        return TaskTrigger.CELERY.value
    background.add_task(resume_inline, task_id, decision, approver_id, comment, settings)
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
