"""Celery 任务：工作流执行/恢复、审批超时扫描。

任务的防重不依赖 Celery：`task_id` 是图的主键，重复投递会在 `run_task` 的
状态机校验与 `executions.idempotency_key` 上被拦住，`acks_late` 只是提高投递可靠性。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.agent.runner import APPROVAL_RESUME_SIGNAL, SkippableDelivery, run_task
from app.core.config import Settings, get_settings
from app.core.errors import ConflictError
from app.core.logging import configure_logging
from app.db.session import Database
from app.services import workflow_service as wf
from app.services.task_dispatch import mark_task_failed
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

_configured = False


def _settings() -> Settings:
    global _configured
    resolved = get_settings()
    if not _configured:
        configure_logging(resolved)
        _configured = True
    return resolved


def _is_task_locked(exc: BaseException) -> bool:
    """锁冲突说明任务已被其他执行者持有，不能据此判终态。"""
    return isinstance(exc, ConflictError) and exc.code == "TASK_LOCKED"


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
    self: Any, task_id: str, resume_value: dict[str, Any] | None = None
) -> dict[str, Any]:
    """执行或恢复一次任务工作流；异常时兜底落 failed，避免任务永久停留。"""
    settings = _settings()
    try:
        result = asyncio.run(run_task(task_id, resume_value, settings=settings))
    except SkippableDelivery as exc:
        # 重复/迟到/伪造/尚未落库的投递：只告警并确认消息，绝不把等待中的任务判失败
        logger.warning(
            "worker.run_skipped",
            extra={"event": "task", "task_id": task_id, "error_code": exc.code},
        )
        return _skipped_summary(task_id, exc.code)
    except Exception as exc:
        if _is_task_locked(exc):
            logger.warning(
                "worker.run_locked", extra={"event": "task", "task_id": task_id}
            )
            return _skipped_summary(task_id, "TASK_LOCKED")
        logger.exception("worker.run_failed", extra={"event": "task", "task_id": task_id})
        resume = resume_value is not None
        try:
            asyncio.run(
                mark_task_failed(
                    settings,
                    task_id,
                    "RESUME_ERROR" if resume else "WORKFLOW_ERROR",
                    "工作流恢复失败" if resume else "工作流执行异常",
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
        # 超时结果已经在 `expire_approvals` 里落库，这里只发唤醒信号
        run_workflow.delay(str(item["task_id"]), dict(APPROVAL_RESUME_SIGNAL))
    logger.info(
        "worker.expire_approvals",
        extra={"event": "approval", "status": len(expired)},
    )
    return {"expired": len(expired), "tasks": [str(item["task_id"]) for item in expired]}


async def _expire(settings: Settings) -> list[dict[str, Any]]:
    database = Database(settings)
    try:
        async with database.session() as session:
            return await wf.expire_approvals(session, now=wf.business_now(settings))
    finally:
        await database.dispose()
