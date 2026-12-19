"""工作流触发方式：inline（BackgroundTasks）与 celery（投递到 worker）。

消息只携带 `task_id` 与 `action_version`：
- 真正的动作（run / clarify_resume / approval_resume）持久化在 `tasks.action`；
- 审批决定仍然只由 OPS-001 的领域命令写入数据库，队列不能携带决定内容。

任务的互斥与 fencing 由 PostgreSQL advisory lock + 租约保证，不再依赖 Redis。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import BackgroundTasks

from app.agent.runner import (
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
from app.services.lease_service import LeaseLost

logger = logging.getLogger(__name__)

TERMINAL_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
)


def _is_task_locked(exc: BaseException) -> bool:
    """锁/租约冲突代表"有执行者正在跑"，不能据此把任务判为终态。"""
    if not isinstance(exc, ConflictError):
        return False
    return exc.code in {"TASK_LOCKED", "TASK_LEASE_HELD"}


def _log_skipped(kind: str, task_id: str, code: str) -> None:
    """失效/重复/迟到投递：结构化告警后确认消息，不改变任何业务状态。"""
    logger.warning(
        f"dispatch.{kind}_skipped",
        extra={"event": "task", "task_id": task_id, "error_code": code},
    )


async def mark_task_failed(
    settings: Settings, task_id: str, code: str, message: str
) -> None:
    """把任务置为 failed（行锁 + 终态短路），并补 finished_at 与 ERROR 事件。

    仅用于"尚未被任何 Worker 认领"的投递失败（例如 broker 不可用）；
    已持有租约的 Worker 使用 `task_service.mark_task_failed_fenced`。
    """
    database = Database(settings)
    try:
        async with database.session() as session:
            task = await session.get(Task, uuid.UUID(task_id), with_for_update=True)
            if task is None or task.status in TERMINAL_STATUSES:
                return
            # 有存活的租约持有者时，兜底失败不能越过 fence 改写任务
            if (
                task.lease_token is not None
                and task.lease_expires_at is not None
                and task.lease_expires_at > clock.now()
            ):
                logger.warning(
                    "dispatch.mark_failed_skipped_leased",
                    extra={"event": "task", "task_id": task_id},
                )
                return
            now = clock.now()
            task.status = TaskStatus.FAILED
            task.error_code = code[:64]
            task.error_message = message
            task.pending = {}
            task.finished_at = now
            task.action = "idle"
            task.action_version = int(task.action_version) + 1
            task.lease_owner = None
            task.lease_token = None
            task.lease_expires_at = None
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


async def run_inline(task_id: str, action_version: int, settings: Settings) -> None:
    try:
        await run_with_compatible_loop(
            lambda: run_task(task_id, action_version=action_version, settings=settings)
        )
    except SkippableDelivery as exc:
        _log_skipped("run", task_id, exc.code)
        return
    except Exception as exc:
        if isinstance(exc, LeaseLost) or _is_task_locked(exc):
            logger.warning(
                "dispatch.run_locked", extra={"event": "task", "task_id": task_id}
            )
            return
        logger.exception("dispatch.run_failed", extra={"event": "task", "task_id": task_id})
        await mark_task_failed(settings, task_id, "WORKFLOW_ERROR", "工作流执行异常")


async def resume_inline(task_id: str, action_version: int, settings: Settings) -> None:
    try:
        await run_with_compatible_loop(
            lambda: resume_with_approval(
                task_id, action_version=action_version, settings=settings
            )
        )
    except SkippableDelivery as exc:
        _log_skipped("resume", task_id, exc.code)
        return
    except Exception as exc:
        if isinstance(exc, LeaseLost) or _is_task_locked(exc):
            logger.warning(
                "dispatch.resume_locked", extra={"event": "task", "task_id": task_id}
            )
            return
        # 已接受的 action 不得因投递/执行异常被判 failed；保持 queued 等待恢复扫描
        logger.exception(
            "dispatch.resume_failed_recoverable",
            extra={"event": "task", "task_id": task_id},
        )


async def clarify_inline(task_id: str, action_version: int, settings: Settings) -> None:
    try:
        await run_with_compatible_loop(
            lambda: resume_with_clarification(
                task_id, action_version=action_version, settings=settings
            )
        )
    except SkippableDelivery as exc:
        _log_skipped("clarify", task_id, exc.code)
        return
    except Exception as exc:
        if isinstance(exc, LeaseLost) or _is_task_locked(exc):
            logger.warning(
                "dispatch.clarify_locked", extra={"event": "task", "task_id": task_id}
            )
            return
        logger.exception(
            "dispatch.clarify_failed_recoverable",
            extra={"event": "task", "task_id": task_id},
        )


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


def enqueue_run(
    task_id: str, action_version: int, settings: Settings, background: BackgroundTasks
) -> str:
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(run_workflow, task_id, action_version)
        return TaskTrigger.CELERY.value
    background.add_task(run_inline, task_id, action_version, settings)
    return TaskTrigger.INLINE.value


def enqueue_resume(
    task_id: str,
    action_version: int,
    settings: Settings,
    background: BackgroundTasks,
) -> str:
    """只投递"审批决定已落库，请恢复"的唤醒：消息只含 task_id + action_version。"""
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(run_workflow, task_id, action_version)
        return TaskTrigger.CELERY.value
    background.add_task(resume_inline, task_id, action_version, settings)
    return TaskTrigger.INLINE.value


def enqueue_clarify(
    task_id: str,
    action_version: int,
    settings: Settings,
    background: BackgroundTasks,
) -> str:
    if settings.task_trigger is TaskTrigger.CELERY:
        from app.worker.tasks import run_workflow

        _enqueue(run_workflow, task_id, action_version)
        return TaskTrigger.CELERY.value
    background.add_task(clarify_inline, task_id, action_version, settings)
    return TaskTrigger.INLINE.value
