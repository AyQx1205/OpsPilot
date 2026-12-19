"""阶段七集成测试：Redis 幂等键/缓存/任务锁，以及 Celery（eager）执行路径。

Celery 用 `task_always_eager=True` 在进程内执行任务体，等价于 worker 收到消息后的
行为，因此既验证了任务函数，又不依赖真实 broker 连接。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import pytest
from conftest import ADMIN_TOKEN

from app.agent.runner import run_task
from app.core import clock
from app.core.clock import FrozenClock
from app.core.config import TaskTrigger
from app.core.errors import ConflictError
from app.core.redis import RedisClient
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.session import Database
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

BOB = 2
PROJ_A = 1
WINDOW_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
RESOURCE_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"


class FakeToolClient:
    """无状态假客户端：只提供本用例所需的 MCP 读/写结果。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.resources: list[str] = []

    async def close(self) -> None:
        return None

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        if name == "check_quota":
            return {
                "project_id": arguments.get("project_id"),
                "fits": True,
                "remaining": {"cpu": 8.0, "memory_gb": 16.0, "count": 4},
            }
        if name == "query_deployment":
            return {"items": []}
        if name == "query_project_members":
            return {
                "items": [
                    {
                        "user_id": 5,
                        "username": "erin",
                        "display_name": "Erin",
                        "role": "developer",
                        "joined_at": "2026-01-01T00:00:00+00:00",
                    }
                ]
            }
        if name == "check_permission":
            return {"all_granted": False, "grants": []}
        if name == "create_resource_request":
            code = "vm-stg-0004"
            self.resources.append(code)
            return {
                "resource_ids": [4],
                "codes": [code],
                "project_id": arguments.get("project_id"),
                "allocated_at": WINDOW_NOW.isoformat(),
            }
        if name == "query_resource":
            return {
                "items": [{"code": code, "status": "allocated"} for code in self.resources],
                "total": len(self.resources),
            }
        return {}


async def create_task(settings: Any) -> str:
    database = Database(settings)
    try:
        async with database.session() as session:
            task = Task(
                id=uuid.uuid4(),
                user_id=BOB,
                project_id=PROJ_A,
                input_text=RESOURCE_TEXT,
                status=TaskStatus.QUEUED,
            )
            session.add(task)
            await session.flush()
            return str(task.id)
    finally:
        await database.dispose()


async def fetchval(dsn: str, sql: str, *args: Any) -> Any:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


@pytest.fixture
def seeded(settings: Any, clean_db: None) -> Any:
    async def _seed() -> None:
        database = Database(settings)
        try:
            async with database.session() as session:
                await seed_all(session)
        finally:
            await database.dispose()

    asyncio.run(_seed())
    previous = clock.default_clock()
    clock.set_default_clock(FrozenClock(WINDOW_NOW))
    try:
        yield settings
    finally:
        clock.set_default_clock(previous)


async def test_pg_advisory_lock_blocks_concurrent_run(
    seeded: Any, settings: Any, db_dsn: str
) -> None:
    """执行互斥已从 Redis 迁移到 PostgreSQL advisory lock（Redis 不可用也不放行）。"""
    from app.db.session import Database
    from app.services.lease_service import task_advisory_lock

    task_id = await create_task(settings)
    database = Database(settings)
    holder = Database(settings)
    try:
        async with task_advisory_lock(holder, uuid.UUID(task_id)) as acquired:
            assert acquired is True
            with pytest.raises(ConflictError) as excinfo:
                await run_task(task_id, settings=settings)
            assert excinfo.value.code == "TASK_LOCKED"
            assert excinfo.value.http_status == 409
            # 锁被占用时不得改动任务状态
            assert (
                await fetchval(
                    db_dsn, "select status from tasks where id = $1", uuid.UUID(task_id)
                )
                == "queued"
            )
    finally:
        await holder.dispose()
        await database.dispose()


async def test_celery_eager_runs_workflow_to_approval(
    seeded: Any, settings: Any, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    celery_settings = settings.model_copy(update={"task_trigger": TaskTrigger.CELERY})
    fake = FakeToolClient()
    monkeypatch.setattr(
        "app.agent.runner.MCPToolClient.from_settings", lambda *_a, **_k: fake
    )

    from app.worker import tasks as worker_tasks
    from app.worker.celery_app import celery_app

    monkeypatch.setattr(worker_tasks, "get_settings", lambda: celery_settings)
    previous_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = True
    try:
        task_id = await create_task(celery_settings)
        # .delay 在 eager 模式下同步执行任务体；放到线程里避免 asyncio.run 与测试事件循环冲突
        await asyncio.to_thread(worker_tasks.run_workflow.delay, task_id, None)
    finally:
        celery_app.conf.task_always_eager = previous_eager

    assert (
        await fetchval(db_dsn, "select status from tasks where id = $1", uuid.UUID(task_id))
        == "waiting_approval"
    )
    assert "check_quota" in fake.calls
    assert (
        await fetchval(
            db_dsn, "select count(*) from approvals where task_id = $1", uuid.UUID(task_id)
        )
        == 1
    )


async def test_expire_approvals_task_marks_expired_and_resumes(
    seeded: Any, settings: Any, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    celery_settings = settings.model_copy(update={"task_trigger": TaskTrigger.CELERY})
    fake = FakeToolClient()
    monkeypatch.setattr(
        "app.agent.runner.MCPToolClient.from_settings", lambda *_a, **_k: fake
    )
    from app.worker import tasks as worker_tasks
    from app.worker.celery_app import celery_app

    monkeypatch.setattr(worker_tasks, "get_settings", lambda: celery_settings)
    previous_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = True
    try:
        task_id = await create_task(celery_settings)
        await asyncio.to_thread(worker_tasks.run_workflow.delay, task_id, None)

        conn = await asyncpg.connect(db_dsn)
        try:
            await conn.execute(
                "update approvals set expires_at = $1 where task_id = $2",
                # 用冻结的业务时间而非真实时间，避免用例随运行日期漂移
                clock.now().astimezone(UTC) - timedelta(hours=2),
                uuid.UUID(task_id),
            )
        finally:
            await conn.close()

        result = await asyncio.to_thread(worker_tasks.expire_approvals.apply)
    finally:
        celery_app.conf.task_always_eager = previous_eager

    assert result.get() == {"expired": 1, "tasks": [task_id]}
    assert (
        await fetchval(
            db_dsn, "select status from approvals where task_id = $1", uuid.UUID(task_id)
        )
        == "expired"
    )
    # 超时后工作流被恢复，任务收尾为 APPROVAL_TIMEOUT 且没有执行副作用
    assert (
        await fetchval(db_dsn, "select status from tasks where id = $1", uuid.UUID(task_id))
        == "failed"
    )
    assert (
        await fetchval(
            db_dsn, "select error_code from tasks where id = $1", uuid.UUID(task_id)
        )
        == "APPROVAL_TIMEOUT"
    )
    assert await fetchval(db_dsn, "select count(*) from executions") == 0


def test_broker_failure_keeps_task_queued_for_recovery(
    seeded_client: Any, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """broker 不可用时接口 503，但已创建任务保持 queued 等待恢复扫描，不写 failed。"""
    from app.core.errors import ServiceUnavailableError

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise ServiceUnavailableError("Celery broker 不可用", code="BROKER_UNAVAILABLE")

    monkeypatch.setattr("app.api.v1.tasks.enqueue_run", _boom)
    response = seeded_client.post(
        "/api/v1/tasks",
        json={
            "input_text": "帮我给项目 A 申请一台 2 核 4G 的测试服务器",
            "project_id": PROJ_A,
            "client_request_id": "broker-fail-0001",
        },
        headers={"X-User-Id": str(BOB)},
    )
    assert response.status_code == 503
    assert response.json()["code"] == "BROKER_UNAVAILABLE"

    status = _fetchval_sync(
        db_dsn,
        "select status from tasks where client_request_id = $1",
        "broker-fail-0001",
    )
    code = _fetchval_sync(
        db_dsn,
        "select coalesce(error_code, '') from tasks where client_request_id = $1",
        "broker-fail-0001",
    )
    assert status == "queued"
    assert code == ""


def _fetchval_sync(dsn: str, sql: str, *args: Any) -> Any:
    async def _run() -> Any:
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(_run())


def test_beat_schedule_registers_expire_task(settings: Any) -> None:
    from app.worker.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["expire-approvals"]
    assert entry["task"] == "app.worker.tasks.expire_approvals"
    assert entry["schedule"].run_every.total_seconds() > 0


def test_member_cache_hit_and_invalidate(seeded_client: Any) -> None:
    """只读缓存真实命中，种子/重置后失效。"""
    headers = {"X-User-Id": "1"}
    first = seeded_client.get("/api/v1/projects/1/members", headers=headers)
    assert first.status_code == 200
    assert first.headers["X-Cache"] == "miss"
    assert first.json()["total"] > 0

    second = seeded_client.get("/api/v1/projects/1/members", headers=headers)
    assert second.headers["X-Cache"] == "hit"
    assert second.json() == first.json()

    seeded = seeded_client.post(
        "/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN}
    )
    assert seeded.status_code == 200

    third = seeded_client.get("/api/v1/projects/1/members", headers=headers)
    assert third.headers["X-Cache"] == "miss"


def test_project_detail_cache_hit(seeded_client: Any) -> None:
    headers = {"X-User-Id": "1"}
    first = seeded_client.get("/api/v1/projects/1", headers=headers)
    assert first.status_code == 200 and first.headers["X-Cache"] == "miss"
    second = seeded_client.get("/api/v1/projects/1", headers=headers)
    assert second.headers["X-Cache"] == "hit"
    assert second.json()["code"] == "proj-a"


async def test_client_request_id_uses_redis_and_db(
    seeded: Any, settings: Any, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一 client_request_id 只建一个任务：Redis 快路径 + 数据库唯一约束。"""
    fake = FakeToolClient()
    monkeypatch.setattr(
        "app.agent.runner.MCPToolClient.from_settings", lambda *_a, **_k: fake
    )
    from fastapi import BackgroundTasks

    from app.db.repositories.workflow import TaskRepository
    from app.services import idempotency_service
    from app.services.task_dispatch import enqueue_run

    database = Database(settings)
    redis = RedisClient(settings)
    try:
        async with database.session() as session:
            first = Task(
                id=uuid.uuid4(),
                client_request_id="cid-integration-1",
                user_id=BOB,
                project_id=PROJ_A,
                input_text=RESOURCE_TEXT,
                status=TaskStatus.QUEUED,
            )
            session.add(first)
            await session.commit()
            created_id = str(first.id)

        await idempotency_service.remember(
            redis, "cid-integration-1", created_id, ttl_seconds=300
        )
        cached = await idempotency_service.lookup_task_id(redis, "cid-integration-1")
        assert cached == created_id
        assert (
            await fetchval(
                db_dsn,
                "select count(*) from tasks where client_request_id = $1",
                "cid-integration-1",
            )
            == 1
        )
        # 数据库侧同样按 client_request_id 唯一命中
        async with database.session() as session:
            existing = await TaskRepository(session).get_by_client_request_id("cid-integration-1")
            assert existing is not None and str(existing.id) == created_id
        assert enqueue_run(created_id, 1, settings, BackgroundTasks()) == "inline"
    finally:
        await redis.close()
        await database.dispose()
