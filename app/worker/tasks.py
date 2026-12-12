"""Celery 任务：工作流执行/恢复、审批超时扫描。

任务的防重不依赖 Celery：`task_id` 是图的主键，重复投递会在 `run_task` 的
状态机校验与 `executions.idempotency_key` 上被拦住，`acks_late` 只是提高投递可靠性。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.agent.runner import run_task
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import Database
from app.services import workflow_service as wf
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


@celery_app.task(
    bind=True,
    name="app.worker.tasks.run_workflow",
    acks_late=True,
    max_retries=0,
)
def run_workflow(
    self: Any, task_id: str, resume_value: dict[str, Any] | None = None
) -> dict[str, Any]:
    """执行或恢复一次任务工作流；返回可读的结果摘要。"""
    settings = _settings()
    result = asyncio.run(run_task(task_id, resume_value, settings=settings))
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
        run_workflow.delay(
            str(item["task_id"]),
            {"decision": "timeout", "approver_id": 0, "comment": "审批超时未处理"},
        )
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
