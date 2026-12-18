"""触发方式与 Redis 基础能力单测（不依赖真实 Redis / Celery broker）。"""

from __future__ import annotations

import json
import sys
import types
from typing import Any

import pytest
from fastapi import BackgroundTasks

from app.core.config import Settings, TaskTrigger
from app.core.errors import ConflictError, ServiceUnavailableError
from app.services import idempotency_service, lock_service


class FakeRedis:
    """最小 Redis 替身：只实现本项目用到的命令。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.fail_on_set = False

    def key(self, *parts: str) -> str:
        return ":".join(("opspilot", *parts))

    async def set_nx(self, key: str, value: str = "1", ttl_seconds: int | None = None) -> bool:
        if self.fail_on_set:
            raise ConnectionError("redis down")
        if key in self.store:
            return False
        self.store[key] = value
        return True

    async def release_lock(self, key: str, token: str) -> bool:
        if self.store.get(key) == token:
            del self.store[key]
            return True
        return False

    async def get_json(self, key: str) -> Any:
        raw = self.store.get(key)
        return json.loads(raw) if raw is not None else None

    async def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self.store[key] = json.dumps(value, ensure_ascii=False, default=str)

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                deleted += 1
        return deleted

    async def delete_prefix(self, prefix: str) -> int:
        targets = [key for key in self.store if key.startswith(prefix)]
        return await self.delete(*targets)


def settings_with(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "auth_mode": "dev_header",
        "database_url": (
            "postgresql+asyncpg://opspilot:Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
            "@127.0.0.1:15432/db"
        ),
        "redis_url": "redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:16379/0",
    }
    base.update(overrides)
    return Settings(**base)


def test_inline_trigger_schedules_background_task() -> None:
    from app.services.task_dispatch import enqueue_run

    background = BackgroundTasks()
    settings = settings_with(task_trigger=TaskTrigger.INLINE)
    assert enqueue_run("task-1", settings, background) == "inline"
    assert len(background.tasks) == 1


def test_celery_trigger_delivers_wakeup_signal_without_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """审批恢复消息只携带固定唤醒信号，不得出现任何审批内容。"""
    calls: list[tuple[str, dict[str, Any] | None]] = []

    class FakeTask:
        @staticmethod
        def delay(task_id: str, resume_value: dict[str, Any] | None = None) -> None:
            calls.append((task_id, resume_value))

    monkeypatch.setitem(
        sys.modules, "app.worker.tasks", types.SimpleNamespace(run_workflow=FakeTask)
    )
    from app.services.task_dispatch import enqueue_resume, enqueue_run

    background = BackgroundTasks()
    settings = settings_with(task_trigger=TaskTrigger.CELERY)
    assert enqueue_resume("task-2", settings, background) == "celery"
    assert enqueue_run("task-3", settings, background) == "celery"
    assert calls == [
        ("task-2", {"approval_resume": True}),
        ("task-3", None),
    ]
    resume_value = calls[0][1] or {}
    assert set(resume_value) == {"approval_resume"}
    assert resume_value["approval_resume"] is True
    assert not {"decision", "approver_id", "comment", "decided_at"} & set(resume_value)
    assert len(background.tasks) == 0


def test_inline_trigger_schedules_wakeup_without_decision() -> None:
    """inline 触发同样只传任务号与配置，不传任何审批决定。"""
    from app.services.task_dispatch import enqueue_resume

    background = BackgroundTasks()
    settings = settings_with(task_trigger=TaskTrigger.INLINE)
    assert enqueue_resume("task-5", settings, background) == "inline"
    assert len(background.tasks) == 1
    scheduled = background.tasks[0]
    assert scheduled.args[0] == "task-5"
    assert scheduled.args[1] is settings
    assert "decision" not in "".join(str(arg) for arg in scheduled.args)


def test_broker_unavailable_raises_503(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenTask:
        @staticmethod
        def delay(*_: Any, **__: Any) -> None:
            raise OSError("broker down")

    monkeypatch.setitem(
        sys.modules, "app.worker.tasks", types.SimpleNamespace(run_workflow=BrokenTask)
    )
    from app.services.task_dispatch import enqueue_run

    with pytest.raises(ServiceUnavailableError) as excinfo:
        enqueue_run("task-4", settings_with(task_trigger=TaskTrigger.CELERY), BackgroundTasks())
    assert excinfo.value.code == "BROKER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_redis_lock_is_exclusive_and_releases() -> None:
    redis = FakeRedis()
    key = redis.key(lock_service.task_lock_key("t1"))

    async with lock_service.redis_lock(redis, key, ttl_seconds=10) as first:
        assert first is True
        async with lock_service.redis_lock(redis, key, ttl_seconds=10) as second:
            assert second is False

    async with lock_service.redis_lock(redis, key, ttl_seconds=10) as again:
        assert again is True


@pytest.mark.asyncio
async def test_lock_release_requires_same_token() -> None:
    redis = FakeRedis()
    key = redis.key("lock:task:x")
    assert await redis.set_nx(key, "owner-a") is True
    assert await redis.release_lock(key, "owner-b") is False
    assert await redis.release_lock(key, "owner-a") is True


@pytest.mark.asyncio
async def test_task_lock_degrades_when_redis_down() -> None:
    redis = FakeRedis()
    redis.fail_on_set = True
    async with lock_service.optional_task_lock(redis, "task-x", ttl_seconds=10) as acquired:
        assert acquired is True  # 降级放行，避免 Redis 故障阻断全部工作流


@pytest.mark.asyncio
async def test_idempotency_mapping_roundtrip() -> None:
    redis = FakeRedis()
    assert await idempotency_service.lookup_task_id(redis, "cid-1") is None
    await idempotency_service.remember(redis, "cid-1", "task-1", ttl_seconds=60)
    assert await idempotency_service.lookup_task_id(redis, "cid-1") == "task-1"


@pytest.mark.asyncio
async def test_inline_handlers_skip_failure_on_task_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁冲突时任务仍由当前执行者持有，不能判为终态。"""
    from app.services import task_dispatch

    marked: list[tuple[Any, ...]] = []

    async def fake_run(*_: Any, **__: Any) -> None:
        raise ConflictError("任务正在执行中", code="TASK_LOCKED")

    async def fake_mark(*args: Any) -> None:
        marked.append(args)

    monkeypatch.setattr(task_dispatch, "run_with_compatible_loop", fake_run)
    monkeypatch.setattr(task_dispatch, "mark_task_failed", fake_mark)
    settings = settings_with()

    await task_dispatch.run_inline("task-lock-1", settings)
    await task_dispatch.resume_inline("task-lock-2", settings)
    await task_dispatch.clarify_inline("task-lock-3", {"project_id": 1}, settings)

    assert marked == []


@pytest.mark.asyncio
async def test_inline_resume_failure_marks_task_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import task_dispatch

    marked: list[tuple[Any, ...]] = []

    async def fake_run(*_: Any, **__: Any) -> None:
        raise RuntimeError("graph crashed")

    async def fake_mark(*args: Any) -> None:
        marked.append(args)

    monkeypatch.setattr(task_dispatch, "run_with_compatible_loop", fake_run)
    monkeypatch.setattr(task_dispatch, "mark_task_failed", fake_mark)

    await task_dispatch.resume_inline("task-fail-1", settings_with())

    assert len(marked) == 1
    assert marked[0][1] == "task-fail-1"
    assert marked[0][2] == "RESUME_ERROR"


@pytest.mark.asyncio
async def test_inline_handlers_skip_ignorable_deliveries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失效/重复/伪造投递只告警跳过，不得写 failed。"""
    from app.agent.runner import TaskNotResumable
    from app.services import task_dispatch

    marked: list[tuple[Any, ...]] = []

    async def fake_run(*_: Any, **__: Any) -> None:
        raise TaskNotResumable("任务已完成", code="TASK_NOT_RESUMABLE")

    async def fake_mark(*args: Any) -> None:
        marked.append(args)

    monkeypatch.setattr(task_dispatch, "run_with_compatible_loop", fake_run)
    monkeypatch.setattr(task_dispatch, "mark_task_failed", fake_mark)
    settings = settings_with()

    await task_dispatch.run_inline("task-skip-1", settings)
    await task_dispatch.resume_inline("task-skip-2", settings)
    await task_dispatch.clarify_inline("task-skip-3", {"project_id": 1}, settings)

    assert marked == []
