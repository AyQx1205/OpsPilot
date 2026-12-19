"""OPS-004 任务一致性回归：租约/fencing、advisory lock、checkpoint 对账、
配额串行化、结果不确定（unknown）与恢复扫描。

全部使用真实 PostgreSQL 独立连接与真实 MCP 会话（内存协议），不使用 mock 代替
数据库事务与锁；只清理测试库（opspilot_test）数据。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from app.agent.runner import run_task
from app.core import clock
from app.core.errors import ConflictError
from app.db.models.enums import (
    ExecutionStatus,
    RequestStatus,
    TaskStatus,
)
from app.db.models.workflow import Execution, OpRequest, Task, TaskEvent
from app.db.repositories.workflow import ApprovalRepository, ExecutionRepository
from app.db.session import Database
from app.mcp.client.manager import MCPError
from app.mcp.server import database as mcp_database
from app.services import lease_service as lease
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2
PROJ_A = 1
RESOURCE_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"


@pytest.fixture
async def env(settings: Any, clean_db: None) -> Any:
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)
    try:
        yield database
    finally:
        mcp_database.clear_session_factory()
        await database.dispose()


async def create_task(settings: Any, *, status: TaskStatus = TaskStatus.QUEUED) -> uuid.UUID:
    database = Database(settings)
    try:
        async with database.session() as session:
            task = Task(
                id=uuid.uuid4(),
                user_id=BOB,
                project_id=PROJ_A,
                input_text=RESOURCE_TEXT,
                status=status,
                action="run",
                action_version=1,
            )
            session.add(task)
            await session.flush()
            return task.id
    finally:
        await database.dispose()


async def approve_task(env: Database, settings: Any, task_id: uuid.UUID) -> None:
    async with env.session() as session:
        approvals = list(await ApprovalRepository(session).list_by_task(task_id))
        assert approvals
        await wf.record_approval_decision(
            session,
            approval_id=approvals[0].id,
            approver_id=ALICE,
            decision="approved",
            comment="同意",
            now=wf.business_now(settings),
        )


# ------------------------------ 租约与 fencing ------------------------------


async def test_lease_claim_renew_expire_and_takeover(
    env: Database, settings: Any
) -> None:
    task_id = await create_task(settings)

    async with env.session() as session:
        first = await lease.claim_task_lease(
            session, task_id=task_id, owner="worker-a", ttl_seconds=30
        )
        assert first is not None
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.RUNNING

    # 租约未过期：第二个 Worker 抢不到
    async with env.session() as session:
        assert (
            await lease.claim_task_lease(
                session, task_id=task_id, owner="worker-b", ttl_seconds=30
            )
            is None
        )

    # 心跳续租成功；伪造 token 不能续租
    async with env.session() as session:
        assert (
            await lease.renew_task_lease(
                session, task_id=task_id, token=first.token, ttl_seconds=30
            )
            is True
        )
        assert (
            await lease.renew_task_lease(
                session, task_id=task_id, token="not-the-owner", ttl_seconds=30
            )
            is False
        )

    # 手动让租约过期：另一个 Worker 可以接管，旧 token 立即失效
    async with env.session() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(lease_expires_at=clock.now() - timedelta(seconds=1))
        )
    async with env.session() as session:
        # running + 过期租约先由恢复扫描放回 queued
        assert await lease.requeue_expired_lease(session, task_id) is True
    async with env.session() as session:
        second = await lease.claim_task_lease(
            session, task_id=task_id, owner="worker-b", ttl_seconds=30
        )
        assert second is not None
        assert second.token != first.token

    async with env.session() as session:
        with pytest.raises(lease.LeaseLost):
            await lease.assert_task_lease(session, task_id=task_id, token=first.token)


async def test_old_worker_result_is_rejected_with_zero_writes(
    env: Database, settings: Any
) -> None:
    """旧 Worker 提交结果必须 LEASE_LOST，且不写任务/事件/台账。"""
    from app.services.task_service import apply_graph_result

    task_id = await create_task(settings)
    async with env.session() as session:
        stale = await lease.claim_task_lease(
            session, task_id=task_id, owner="old-worker", ttl_seconds=30
        )
        assert stale is not None

    async with env.session() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(lease_expires_at=clock.now() - timedelta(seconds=1))
        )
    async with env.session() as session:
        assert await lease.requeue_expired_lease(session, task_id) is True
    async with env.session() as session:
        fresh = await lease.claim_task_lease(
            session, task_id=task_id, owner="new-worker", ttl_seconds=30
        )
        assert fresh is not None

    async with env.session() as session:
        with pytest.raises(lease.LeaseLost):
            await apply_graph_result(
                session,
                task_id=task_id,
                result={"status": "succeeded", "final_answer": "old worker"},
                lease_token=stale.token,
            )

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        # 新 Worker 已认领：状态是 running；旧 Worker 没有把它写成 succeeded
        assert task.status is TaskStatus.RUNNING
        events = await session.scalar(
            select(func.count()).select_from(TaskEvent).where(TaskEvent.task_id == task_id)
        )
        assert int(events or 0) == 0
        executions = await session.scalar(select(func.count()).select_from(Execution))
        assert int(executions or 0) == 0


async def test_pg_advisory_lock_serializes_same_task(env: Database, settings: Any) -> None:
    """同一任务上 advisory lock 互斥；释放后下一任可获取。"""
    task_id = await create_task(settings)
    holder = Database(settings)
    contender = Database(settings)
    try:
        async with lease.task_advisory_lock(holder, task_id) as first:
            assert first is True
            async with lease.task_advisory_lock(contender, task_id) as second:
                assert second is False
        async with lease.task_advisory_lock(contender, task_id) as again:
            assert again is True
    finally:
        await contender.dispose()
        await holder.dispose()


async def test_action_version_stale_is_skipped(env: Database, settings: Any) -> None:
    task_id = await create_task(settings)
    with pytest.raises(ConflictError) as excinfo:
        await run_task(str(task_id), action_version=999, settings=settings)
    assert excinfo.value.code == "TASK_ACTION_STALE"

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.QUEUED
        assert task.lease_token is None


async def test_two_workers_cannot_run_same_task_concurrently(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    """两个 Worker 同时处理同一任务：advisory lock/租约只允许一个进入。"""
    task_id = await create_task(settings)
    async with mcp_caller() as caller:
        results = await asyncio.gather(
            run_task(str(task_id), settings=settings, tool_client=caller),
            run_task(str(task_id), settings=settings, tool_client=caller),
            return_exceptions=True,
        )

    successes = [item for item in results if isinstance(item, dict)]
    blocked = [item for item in results if isinstance(item, ConflictError)]
    assert len(successes) == 1, results
    assert len(blocked) == 1, results
    # 第二个 Worker 可能看到 running（TASK_ALREADY_STARTED）、锁冲突或租约占用
    assert blocked[0].code in {
        "TASK_LOCKED",
        "TASK_LEASE_HELD",
        "TASK_ALREADY_STARTED",
    }

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.WAITING_APPROVAL
        executions = await session.scalar(
            select(func.count()).select_from(Execution).where(Execution.task_id == task_id)
        )
        assert int(executions or 0) == 0


# ------------------------------ checkpoint 对账 ------------------------------


async def test_completed_checkpoint_is_projected_without_reexecution(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    """图已完成但任务未投影：接管后直接幂等投影，不重复执行副作用。"""
    task_id = await create_task(settings)
    async with mcp_caller() as caller:
        first = await run_task(str(task_id), settings=settings, tool_client=caller)
    assert first.get("__interrupt__")

    await approve_task(env, settings, task_id)
    async with mcp_caller() as caller:
        second = await run_task(str(task_id), settings=settings, tool_client=caller)
    assert second["status"] == "succeeded"

    # 模拟"checkpoint 已完成但任务未投影"：回退任务投影字段，保留 checkpoint 与台账
    async with env.session() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                status=TaskStatus.QUEUED,
                action="run",
                action_version=1,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                result=None,
                finished_at=None,
                error_code=None,
                error_message=None,
            )
        )

    async with mcp_caller() as caller:
        replay = await run_task(str(task_id), settings=settings, tool_client=caller)
    assert replay["status"] == "succeeded"

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.SUCCEEDED
        executions = (
            await session.scalars(select(Execution).where(Execution.task_id == task_id))
        ).all()
        assert len(executions) == 1  # 没有第二次执行
        assert executions[0].status is ExecutionStatus.SUCCEEDED


# ------------------------------ 恢复扫描 ------------------------------


async def test_recover_scan_finds_undispatched_and_expired_lease(
    env: Database, settings: Any
) -> None:
    from app.worker import tasks as worker_tasks

    queued_id = await create_task(settings)
    running_id = await create_task(settings, status=TaskStatus.RUNNING)
    live_id = await create_task(settings, status=TaskStatus.RUNNING)
    null_lease_id = await create_task(settings, status=TaskStatus.RUNNING)
    now = clock.now()

    async with env.session() as session:
        await session.execute(
            update(Task)
            .where(Task.id == queued_id)
            .values(updated_at=now - timedelta(minutes=5))
        )
        await session.execute(
            update(Task)
            .where(Task.id == running_id)
            .values(
                lease_owner="dead",
                lease_token="dead-token",
                lease_expires_at=now - timedelta(minutes=1),
            )
        )
        await session.execute(
            update(Task)
            .where(Task.id == live_id)
            .values(
                lease_owner="alive",
                lease_token="live-token",
                lease_expires_at=now + timedelta(minutes=5),
            )
        )
        await session.execute(
            update(Task)
            .where(Task.id == null_lease_id)
            .values(lease_owner=None, lease_token=None, lease_expires_at=None)
        )

    stale = await worker_tasks._stale_tasks(settings)
    stale_ids = {item[0] for item in stale}
    assert str(queued_id) in stale_ids
    assert str(running_id) in stale_ids
    assert str(null_lease_id) in stale_ids
    assert str(live_id) not in stale_ids

    async with env.session() as session:
        recovered = await session.get(Task, running_id)
        assert recovered is not None
        assert recovered.status is TaskStatus.QUEUED
        assert recovered.lease_token is None


# ------------------------------ 结果不确定（unknown） ------------------------------


class FlakyCaller:
    """真实 MCP 会话的包装：指定工具抛“传输不确定”错误。"""

    def __init__(self, inner: Any, *, fail_tool: str) -> None:
        self._inner = inner
        self._fail_tool = fail_tool

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == self._fail_tool:
            raise MCPError("连接中断", code="MCP_UNAVAILABLE")
        return await self._inner.call_tool(name, arguments)

    async def close(self) -> None:
        return None


async def test_transport_uncertainty_is_unknown_not_failed(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    task_id = await create_task(settings)
    async with mcp_caller() as caller:
        first = await run_task(str(task_id), settings=settings, tool_client=caller)
    assert first.get("__interrupt__")

    await approve_task(env, settings, task_id)

    async with mcp_caller() as inner:
        flaky = FlakyCaller(inner, fail_tool="create_resource_request")
        result = await run_task(str(task_id), settings=settings, tool_client=flaky)

    assert result["status"] == "failed"
    assert result["errors"][-1]["code"] == "EXECUTION_UNKNOWN"

    async with env.session() as session:
        execution = await session.scalar(
            select(Execution).where(Execution.task_id == task_id)
        )
        assert execution is not None
        assert execution.status is ExecutionStatus.UNKNOWN
        # unknown 可查询，供对账/人工重试
        unknown_rows = await ExecutionRepository(session).list_unknown(task_id)
        assert [row.id for row in unknown_rows] == [execution.id]
        request = await session.scalar(
            select(OpRequest).where(OpRequest.task_id == task_id)
        )
        assert request is not None
        # 结果不确定：不得把可能已提交的副作用伪装成失败
        assert request.status is not RequestStatus.FAILED
        assert request.status in {RequestStatus.APPROVED, RequestStatus.EXECUTING}
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.FAILED
        assert task.error_code == "EXECUTION_UNKNOWN"


# ------------------------------ 配额串行化 ------------------------------


async def test_concurrent_requests_cannot_exceed_quota(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    """两个并发申请争抢最后一个配额：一个成功、一个 QUOTA_EXCEEDED，无部分分配。"""
    async with env.session() as session:
        result = await session.execute(
            text(
                "select count(*) from resources where project_id = :p "
                "and type = 'vm' and status = 'allocated'"
            ),
            {"p": PROJ_A},
        )
        used_count = int(result.scalar_one())
        await session.execute(
            text(
                "update resource_quotas set max_count = :count, cpu_limit = 100, "
                "memory_limit_gb = 100 where project_id = :p and resource_type = 'vm'"
            ),
            {"count": used_count + 1, "p": PROJ_A},
        )

    payload = {
        "resource_type": "vm",
        "cpu": 1,
        "memory_gb": 1,
        "disk_gb": 10,
        "count": 1,
        "env": "staging",
    }
    first_request = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource", payload=payload
    )
    second_request = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource", payload=payload
    )

    async def allocate(caller: Any, request_id: int, key: str) -> dict[str, Any]:
        return await caller.call_tool(
            "create_resource_request",
            {
                "actor": BOB,
                "request_id": request_id,
                "project_id": PROJ_A,
                **payload,
                "idempotency_key": key,
            },
        )

    async with mcp_caller() as caller_a, mcp_caller() as caller_b:
        results = await asyncio.gather(
            allocate(caller_a, first_request, "quota-race-key-1"),
            allocate(caller_b, second_request, "quota-race-key-2"),
            return_exceptions=True,
        )

    successes = [item for item in results if isinstance(item, dict) and item.get("codes")]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1, results
    assert len(failures) == 1, results
    assert getattr(failures[0], "code", "") == "QUOTA_EXCEEDED"

    async with env.session() as session:
        allocated = (
            await session.execute(
                text(
                    "select count(*) from resources where project_id = :p "
                    "and type = 'vm' and status = 'allocated'"
                ),
                {"p": PROJ_A},
            )
        ).scalar_one()
        assert int(allocated) == used_count + 1
        # 失败请求保持 approved，不产生部分分配
        winner_index = results.index(successes[0])
        failed_request_id = (
            second_request if winner_index == 0 else first_request
        )
        status = (
            await session.execute(
                text("select status from op_requests where id = :i"),
                {"i": failed_request_id},
            )
        ).scalar_one()
        assert status == "approved"


# ------------------------------ R1：认领条件与投递失败 ------------------------------


async def test_claim_requires_queued_action_and_matching_version(
    env: Database, settings: Any
) -> None:
    """认领只接受 queued + 非 idle action + 版本匹配，并在同一事务置 running。"""
    task_id = await create_task(settings)

    async with env.session() as session:
        assert (
            await lease.claim_task_lease(
                session,
                task_id=task_id,
                owner="worker-a",
                ttl_seconds=30,
                expected_action="run",
                expected_version=999,
            )
            is None
        )
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.QUEUED

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.action = "idle"
    async with env.session() as session:
        assert (
            await lease.claim_task_lease(
                session,
                task_id=task_id,
                owner="worker-a",
                ttl_seconds=30,
                expected_action="run",
                expected_version=1,
            )
            is None
        )

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.action = "run"
        task.action_version = 1
    async with env.session() as session:
        assert (
            await lease.claim_task_lease(
                session,
                task_id=task_id,
                owner="worker-a",
                ttl_seconds=30,
                expected_action="clarify_resume",
                expected_version=1,
            )
            is None
        )

    async with env.session() as session:
        claimed = await lease.claim_task_lease(
            session,
            task_id=task_id,
            owner="worker-a",
            ttl_seconds=30,
            expected_action="run",
            expected_version=1,
        )
        assert claimed is not None
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.RUNNING
        assert task.lease_token == claimed.token


async def test_broker_failure_keeps_action_queued_and_scan_redelivers(
    env: Database, settings: Any, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已接受 action 投递失败：保持 queued，恢复扫描重投后正常完成。"""
    from fastapi import BackgroundTasks

    from app.core.config import TaskTrigger
    from app.core.errors import ServiceUnavailableError
    from app.services.task_dispatch import enqueue_resume
    from app.worker import tasks as worker_tasks

    task_id = await create_task(settings)
    async with mcp_caller() as caller:
        first = await run_task(str(task_id), settings=settings, tool_client=caller)
        assert first.get("__interrupt__")
        await approve_task(env, settings, task_id)

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.QUEUED
        version = int(task.action_version)

    celery_settings = settings.model_copy(update={"task_trigger": TaskTrigger.CELERY})

    def broken_delay(*_: Any, **__: Any) -> None:
        raise RuntimeError("broker down")

    monkeypatch.setattr(worker_tasks.run_workflow, "delay", broken_delay, raising=False)
    with pytest.raises(ServiceUnavailableError):
        enqueue_resume(str(task_id), version, celery_settings, BackgroundTasks())

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.QUEUED
        assert task.action == "approval_resume"
        assert task.action_version == version
        # 让恢复扫描认为这是"未投递成功"的旧消息
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(updated_at=clock.now() - timedelta(minutes=5))
        )

    delivered: list[tuple[str, int]] = []
    monkeypatch.setattr(
        worker_tasks.run_workflow,
        "delay",
        lambda tid, ver: delivered.append((tid, int(ver))),
        raising=False,
    )
    monkeypatch.setattr(worker_tasks, "_settings", lambda: celery_settings)
    summary = await asyncio.to_thread(worker_tasks.recover_stale_tasks)
    assert summary["recovered"] >= 1
    assert (str(task_id), version) in delivered

    async with mcp_caller() as caller:
        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )
    assert result["status"] == "succeeded"


async def test_multi_project_quota_race_has_no_partial_allocation(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    """不同项目并发争抢同一资源池：锁顺序保证只有一个成功，无部分分配。"""
    async with env.session() as session:
        await session.execute(
            text(
                "update resources set status = 'maintenance' "
                "where type = 'vm' and status = 'available' and code <> 'vm-stg-0004'"
            )
        )
        for project_id in (1, 2):
            used = (
                await session.execute(
                    text(
                        "select count(*) from resources where project_id = :p "
                        "and type = 'vm' and status = 'allocated'"
                    ),
                    {"p": project_id},
                )
            ).scalar_one()
            await session.execute(
                text(
                    "update resource_quotas set max_count = :count, cpu_limit = 100, "
                    "memory_limit_gb = 100 where project_id = :p and resource_type = 'vm'"
                ),
                {"count": int(used) + 1, "p": project_id},
            )

    payload = {
        "resource_type": "vm",
        "cpu": 1,
        "memory_gb": 1,
        "disk_gb": 10,
        "count": 1,
        "env": "staging",
    }
    request_a = await approved_request_factory(
        env, actor_id=BOB, project_id=1, request_type="resource", payload=payload
    )
    request_b = await approved_request_factory(
        env, actor_id=BOB, project_id=2, request_type="resource", payload=payload
    )

    async def allocate(caller: Any, request_id: int, project_id: int, key: str) -> Any:
        return await caller.call_tool(
            "create_resource_request",
            {
                "actor": BOB,
                "request_id": request_id,
                "project_id": project_id,
                **payload,
                "idempotency_key": key,
            },
        )

    async with mcp_caller() as caller_a, mcp_caller() as caller_b:
        results = await asyncio.gather(
            allocate(caller_a, request_a, 1, "multi-proj-key-1"),
            allocate(caller_b, request_b, 2, "multi-proj-key-2"),
            return_exceptions=True,
        )

    successes = [item for item in results if isinstance(item, dict) and item.get("codes")]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(successes) == 1, results
    assert len(failures) == 1, results
    assert getattr(failures[0], "code", "") in {"NO_RESOURCE_AVAILABLE", "QUOTA_EXCEEDED"}

    async with env.session() as session:
        assigned = (
            await session.execute(
                text(
                    "select project_id, count(*) from resources "
                    "where code = 'vm-stg-0004' group by project_id"
                )
            )
        ).all()
        assert len(assigned) == 1
        assert assigned[0][1] == 1
        assert assigned[0][0] in (1, 2)
        total = (
            await session.execute(
                text(
                    "select count(*) from resources where project_id in (1, 2) "
                    "and type = 'vm' and status = 'allocated'"
                )
            )
        ).scalar_one()
        # 原各有 2/1 台已分配，本次只增加 1 台
        assert int(total) in (4, 5)


async def test_abandon_lease_requeues_and_allows_reclaim(
    env: Database, settings: Any
) -> None:
    """主动放弃租约后任务回到 queued，可被重新认领；不会留下 running+无租约。"""
    task_id = await create_task(settings)
    async with env.session() as session:
        first = await lease.claim_task_lease(
            session, task_id=task_id, owner="worker-a", ttl_seconds=30,
            expected_action="run", expected_version=1,
        )
        assert first is not None
    async with env.session() as session:
        assert (
            await lease.abandon_task_lease(
                session, task_id=task_id, token=first.token
            )
            is True
        )
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.QUEUED
        assert task.lease_token is None
        assert task.action == "run"
        assert task.action_version == 1
    async with env.session() as session:
        second = await lease.claim_task_lease(
            session, task_id=task_id, owner="worker-b", ttl_seconds=30,
            expected_action="run", expected_version=1,
        )
        assert second is not None
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.RUNNING
        assert task.lease_token == second.token


async def test_quota_transaction_failure_rolls_back_allocation(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配额/资源分配事务中途失败：申请保持 approved，资源不产生部分分配。"""
    from app.mcp.server.tools import resource as resource_tool

    request_id = await approved_request_factory(
        env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload={
            "resource_type": "vm",
            "cpu": 1,
            "memory_gb": 1,
            "disk_gb": 10,
            "count": 1,
            "env": "staging",
        },
    )
    async with env.session() as session:
        before = (
            await session.execute(
                text(
                    "select count(*) from resources where project_id is null "
                    "and type = 'vm' and status = 'available'"
                )
            )
        ).scalar_one()

    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("after allocation, before commit")

    monkeypatch.setattr(resource_tool, "mark_request_executed", boom)
    async with mcp_caller() as caller:
        with pytest.raises(MCPError) as excinfo:
            await caller.call_tool(
                "create_resource_request",
                {
                    "actor": BOB,
                    "request_id": request_id,
                    "project_id": PROJ_A,
                    "resource_type": "vm",
                    "cpu": 1,
                    "memory_gb": 1,
                    "disk_gb": 10,
                    "count": 1,
                    "env": "staging",
                    "idempotency_key": "quota-rollback-key",
                },
            )
        assert excinfo.value.code == "INTERNAL_ERROR"

    async with env.session() as session:
        after = (
            await session.execute(
                text(
                    "select count(*) from resources where project_id is null "
                    "and type = 'vm' and status = 'available'"
                )
            )
        ).scalar_one()
        assert after == before
        request_status = (
            await session.execute(
                text("select status from op_requests where id = :i"),
                {"i": request_id},
            )
        ).scalar_one()
        assert request_status == "approved"
