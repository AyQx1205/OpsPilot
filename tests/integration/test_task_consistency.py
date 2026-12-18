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
from app.db.repositories.workflow import ApprovalRepository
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
        assert task.status is TaskStatus.QUEUED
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
    assert blocked[0].code in {"TASK_LOCKED", "TASK_LEASE_HELD"}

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
                status=TaskStatus.RUNNING,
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

    stale = await worker_tasks._stale_tasks(settings)
    stale_ids = {item[0] for item in stale}
    assert str(queued_id) in stale_ids
    assert str(running_id) in stale_ids
    assert str(live_id) not in stale_ids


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
