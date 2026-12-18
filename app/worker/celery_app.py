"""Celery 应用。

- broker / backend 复用 Redis（与缓存、锁、幂等键同一个实例，key 前缀隔离）；
- worker 执行 `run_workflow`（首次执行与审批恢复共用同一个任务）；
- beat 每 `APPROVAL_SCAN_SECONDS` 秒扫描审批超时。

启动：
    celery -A app.worker.celery_app:celery_app worker --loglevel=info --pool=solo
    celery -A app.worker.celery_app:celery_app beat --loglevel=info
Windows 下 worker 必须用 `--pool=solo`（billiard 的 fork 语义在 Windows 不可用）。
"""

from __future__ import annotations

from celery import Celery
from celery.schedules import schedule

from app.core.config import Settings, get_settings


def build_celery_app(settings: Settings | None = None) -> Celery:
    resolved = settings or get_settings()
    app = Celery(
        "opspilot",
        # broker 与 result backend 使用与缓存/锁/幂等键同一个 Redis 实例与认证密码
        broker=resolved.redis_connection_url,
        backend=resolved.redis_connection_url,
        # worker 启动时导入任务模块，否则任务不会被注册
        include=["app.worker.tasks"],
    )
    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone=resolved.business_timezone,
        enable_utc=True,
        task_default_queue=resolved.celery_queue,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_track_started=True,
        task_time_limit=900,
        broker_connection_retry_on_startup=True,
        result_expires=3600,
    )
    app.conf.beat_schedule = {
        "expire-approvals": {
            "task": "app.worker.tasks.expire_approvals",
            "schedule": schedule(run_every=resolved.approval_scan_seconds),
        },
        # 轻量恢复扫描：queued 未投递成功 / running 租约过期
        "recover-stale-tasks": {
            "task": "app.worker.tasks.recover_stale_tasks",
            "schedule": schedule(run_every=60),
        },
    }
    return app


celery_app = build_celery_app()
