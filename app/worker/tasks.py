"""Celery 任务：工作流执行/恢复、审批超时扫描、过期任务恢复扫描。

消息只携带 `task_id` 与 `action_version`；动作由数据库中的 `tasks.action` 决定。
执行互斥、租约与 fencing 见 `app/services/lease_service.py`，worker 本身不做正确性假设。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select

from app.agent.runner import SkippableDelivery, run_task
from app.core import clock
from app.core.config import Settings, get_settings
from app.core.errors import ConflictError
from app.core.logging import configure_logging
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.session import Database
from app.services import workflow_service as wf
from app.services.lease_service import LeaseLost, requeue_expired_lease
from app.services.task_dispatch import mark_task_failed
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

_configured = False

# 恢复扫描：queued 超过该时长仍未投递成功、running 租约已过期
QUEUED_STALE_AFTER_SECONDS = 30


def _settings() -> Settings:
    global _configured
    resolved = get_settings()
    if not _configured:
        configure_logging(resolved)
        _configured = True
    return resolved


def _is_skippable(exc: BaseException) -> bool:
    """锁/租约冲突说明任务已有执行者，不能据此判终态。"""
    if isinstance(exc, (SkippableDelivery, LeaseLost)):
        return True
    return isinstance(exc, ConflictError) and exc.code in {"TASK_LOCKED", "TASK_LEASE_HELD"}


def _skipped_summary(task_id: str, reason: str) -> dict[str, Any]:
    """可安全忽略的投递：正常确认消息，任务与审批状态保持不变。"""
    return {
        "task_id": task_id,
        "status": "skipped",
        "skipped": True,
        "reason": reason,
        "interrupted": False,
        "request_nos": [],
    }


@celery_app.task(
    bind=True,
    name="app.worker.tasks.run_workflow",
    acks_late=True,
    max_retries=0,
)
def run_workflow(
    self: Any, task_id: str, action_version: int | None = None
) -> dict[str, Any]:
    """执行或恢复一次任务工作流；异常时兜底落 failed，避免任务永久停留。"""
    settings = _settings()
    try:
        result = asyncio.run(
            run_task(task_id, action_version=action_version, settings=settings)
        )
    except SkippableDelivery as exc:
        # 重复/迟到/版本过期/租约冲突：只告警并确认消息，绝不改变任务状态
        logger.warning(
            "worker.run_skipped",
            extra={"event": "task", "task_id": task_id, "error_code": exc.code},
        )
        return _skipped_summary(task_id, exc.code)
    except Exception as exc:
        if _is_skippable(exc):
            reason = getattr(exc, "code", "TASK_LOCKED")
            logger.warning(
                "worker.run_locked",
                extra={"event": "task", "task_id": task_id, "error_code": reason},
            )
            return _skipped_summary(task_id, reason)
        logger.exception("worker.run_failed", extra={"event": "task", "task_id": task_id})
        # 只有"仍未被认领的初始执行"才允许系统 failed；
        # 已接受 action 的任务保持 queued，交给恢复扫描重投。
        if asyncio.run(_should_mark_failed(settings, task_id)):
            try:
                asyncio.run(
                    mark_task_failed(
                        settings,
                        task_id,
                        "WORKFLOW_ERROR",
                        "工作流执行异常",
                    )
                )
            except Exception:
                logger.exception(
                    "worker.mark_failed_error",
                    extra={"event": "task", "task_id": task_id},
                )
        raise
    summary = {
        "task_id": task_id,
        "status": result.get("status"),
        "interrupted": bool(result.get("__interrupt__")),
        "request_nos": result.get("request_nos") or [],
    }
    logger.info("worker.run_workflow", extra={"event": "task", "task_id": task_id})
    return summary


@celery_app.task(name="app.worker.tasks.expire_approvals")
def expire_approvals() -> dict[str, Any]:
    """把超时的待审批单据置为 expired，并逐个恢复工作流为 timeout。"""
    settings = _settings()
    expired = asyncio.run(_expire(settings))
    for item in expired:
        # 超时结果与 approval_resume 动作已在同一事务落库，这里只带版本号唤醒
        run_workflow.delay(str(item["task_id"]), int(item.get("action_version") or 0))
    logger.info(
        "worker.expire_approvals",
        extra={"event": "approval", "status": len(expired)},
    )
    return {"expired": len(expired), "tasks": [str(item["task_id"]) for item in expired]}


@celery_app.task(name="app.worker.tasks.recover_stale_tasks")
def recover_stale_tasks() -> dict[str, Any]:
    """轻量恢复扫描：未投递成功的 queued 与租约过期的 running。"""
    settings = _settings()
    tasks = asyncio.run(_stale_tasks(settings))
    for task_id, action, version in tasks:
        # 扫描本身不加锁；真正的互斥仍由 advisory lock + 租约保证
        run_workflow.delay(task_id, version)
        logger.warning(
            "worker.recover_dispatched",
            extra={"event": "task", "task_id": task_id, "code": action},
        )
    return {"recovered": len(tasks), "tasks": [item[0] for item in tasks]}


async def _expire(settings: Settings) -> list[dict[str, Any]]:
    database = Database(settings)
    try:
        async with database.session() as session:
            return await wf.expire_approvals(session, now=wf.business_now(settings))
    finally:
        await database.dispose()


async def _should_mark_failed(settings: Settings, task_id: str) -> bool:
    """仅未认领的初始 run 才允许 worker 兜底失败。"""
    database = Database(settings)
    try:
        async with database.session() as session:
            task = await session.get(Task, uuid.UUID(task_id))
            if task is None or task.status is not TaskStatus.QUEUED:
                return False
            return task.action == "run" and task.lease_token is None
    finally:
        await database.dispose()


async def _stale_tasks(settings: Settings) -> list[tuple[str, str, int]]:
    database = Database(settings)
    now = clock.now()
    try:
        async with database.session() as session:
            dispatch_cutoff = now - timedelta(seconds=QUEUED_STALE_AFTER_SECONDS)
            rows = (
                await session.scalars(
                    select(Task)
                    .where(
                        or_(
                            (Task.status == TaskStatus.QUEUED)
                            & (Task.updated_at < dispatch_cutoff),
                            (Task.status == TaskStatus.RUNNING)
                            & (
                                Task.lease_expires_at.is_(None)
                                | (Task.lease_expires_at < now)
                            ),
                        )
                    )
                    .order_by(Task.updated_at)
                    .limit(50)
                )
            ).all()
            recovered: list[tuple[str, str, int]] = []
            for task in rows:
                if task.action == "idle":
                    continue
                if task.status is TaskStatus.RUNNING and not await requeue_expired_lease(
                    session, task.id
                ):
                    # 过期租约：先把任务放回 queued，再按当前 action/version 重投
                    continue
                recovered.append(
                    (str(task.id), task.action, int(task.action_version))
                )
            return recovered
    finally:
        await database.dispose()
