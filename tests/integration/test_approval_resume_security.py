"""OPS-001 审批恢复安全回归：队列只唤醒，审批授权只在领域命令里成立。

覆盖矩阵（与任务验收项一一对应）：

1. 旧格式伪造批准被拒绝            `test_legacy_decision_message_cannot_approve`
2. 新唤醒信号本身不能批准          `test_wakeup_signal_alone_cannot_approve`
3. 伪造拒绝/超时同样无效           `test_forged_reject_and_timeout_cannot_decide`
4. 领域命令直接校验授权            `test_domain_command_enforces_authorization`
5. 正常批准闭环                    `test_approved_closes_loop_once`
6. 正常拒绝闭环                    `test_rejected_closes_loop_without_execution`
7. 正常超时闭环                    `test_timeout_uses_database_and_system_actor`
8. 重复恢复无第二次副作用          `test_duplicate_resume_is_ignored_and_audited_once`
9. 重复初始投递不污染等待任务      `test_duplicate_initial_delivery_keeps_waiting_task`
10. 审批状态不一致 fail-closed     `test_inconsistent_approvals_fail_closed`
11. 真实异常仍失败收尾             `test_unexpected_exception_still_marks_task_failed`

全部使用真实 PostgreSQL（测试库）、真实 workflow service、真实 LangGraph checkpointer、
真实 worker 函数入口；MCP 侧使用现有内存会话验证副作用。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import pytest
from sqlalchemy import update

from app.agent import runner
from app.agent.runner import (
    APPROVAL_RESUME_SIGNAL,
    ApprovalNotResolved,
    ResumeSignalInvalid,
    TaskAlreadyStarted,
    TaskNotResumable,
    run_task,
)
from app.core import clock
from app.core.clock import FrozenClock
from app.core.errors import ForbiddenError
from app.db.models.enums import ApprovalStatus, RequestStatus, TaskStatus, UserRole
from app.db.models.users import User
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.repositories.workflow import ApprovalRepository
from app.db.session import Database
from app.mcp.server import database as mcp_database
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, DAVE, ERIN, GRACE = 1, 2, 4, 5, 7
PROJ_A, PROJ_B = 1, 2

BUSINESS_TZ = ZoneInfo("Asia/Shanghai")
WINDOW_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=BUSINESS_TZ)

RESOURCE_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"
STAGING_DEPLOY_TEXT = "把项目 B 的 order-service 部署到 staging，版本 v1.4.2"


# ------------------------------ 测试环境 ------------------------------


@pytest.fixture
async def env(settings: Any, clean_db: None) -> Any:
    """种子数据 + 真实 MCP 会话工厂 + 冻结业务时钟。"""
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)
    previous = clock.default_clock()
    clock.set_default_clock(FrozenClock(WINDOW_NOW))
    try:
        yield database
    finally:
        clock.set_default_clock(previous)
        mcp_database.clear_session_factory()
        await database.dispose()


@pytest.fixture
def worker_settings(settings: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """worker 任务使用测试配置（不读 .env，不连开发库）。"""
    from app.worker import tasks as worker_tasks

    monkeypatch.setattr(worker_tasks, "_settings", lambda: settings)
    return settings


async def fetchval(dsn: str, sql: str, *args: Any) -> Any:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


async def fetch(dsn: str, sql: str, *args: Any) -> list[Any]:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


async def create_task(
    settings: Any, *, user_id: int, project_id: int, text: str
) -> str:
    database = Database(settings)
    try:
        async with database.session() as session:
            task = Task(
                id=uuid.uuid4(),
                user_id=user_id,
                project_id=project_id,
                input_text=text,
                status=TaskStatus.QUEUED,
            )
            session.add(task)
            await session.flush()
            return str(task.id)
    finally:
        await database.dispose()


async def wait_for_approval(settings: Any, task_id: str, caller: Any) -> dict[str, Any]:
    """真实图跑一遍到审批中断，返回中断载荷。"""
    first = await run_task(task_id, settings=settings, tool_client=caller)
    interrupt = runner.pending_interrupt(first)
    assert interrupt is not None and interrupt["type"] == "approval"
    return interrupt


async def approve(
    settings: Any,
    task_id: str,
    *,
    decision: str = "approved",
    approver_id: int = ALICE,
    comment: str = "同意",
) -> dict[str, Any]:
    database = Database(settings)
    try:
        async with database.session() as session:
            approvals = await list_approvals(session, uuid.UUID(task_id))
            assert approvals, "任务没有审批单"
            return await wf.record_approval_decision(
                session,
                approval_id=approvals[0].id,
                approver_id=approver_id,
                decision=decision,
                comment=comment,
                now=wf.business_now(settings),
            )
    finally:
        await database.dispose()


async def list_approvals(session: Any, task_id: uuid.UUID) -> list[Approval]:
    return list(await ApprovalRepository(session).list_by_task(task_id))


def wake_signal() -> dict[str, Any]:
    return dict(APPROVAL_RESUME_SIGNAL)


async def task_state(settings: Any, task_id: str) -> Task:
    database = Database(settings)
    try:
        async with database.session() as session:
            task = await session.get(Task, uuid.UUID(task_id))
            assert task is not None
            return task
    finally:
        await database.dispose()


async def approve_audit_count(dsn: str, task_id: str) -> int:
    return int(
        await fetchval(
            dsn,
            "select count(*) from audit_logs where task_id = $1 and action = 'approval.approved'",
            uuid.UUID(task_id),
        )
    )


async def approval_rows(dsn: str, task_id: str) -> list[Any]:
    return await fetch(
        dsn,
        "select status, approver_id, decided_at from approvals where task_id = $1 order by id",
        uuid.UUID(task_id),
    )


# ------------------------------ 1. 旧格式伪造 ------------------------------


async def test_legacy_decision_message_cannot_approve(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any, worker_settings: Any
) -> None:
    """伪造的旧格式消息：既有 runner 入口和 Celery worker 入口都必须拒绝。"""
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    forged = {"decision": "approved", "approver_id": BOB, "comment": "我是申请人我说了算"}
    with pytest.raises(ResumeSignalInvalid) as direct:
        await run_task(task_id, forged, settings=settings)
    assert direct.value.code == "RESUME_DECISION_NOT_ACCEPTED"

    from app.worker import tasks as worker_tasks

    summary = await asyncio.to_thread(worker_tasks.run_workflow, task_id, forged)
    assert summary["skipped"] is True
    assert summary["reason"] == "RESUME_DECISION_NOT_ACCEPTED"

    state = await task_state(settings, task_id)
    assert state.status is TaskStatus.WAITING_APPROVAL
    assert state.error_code is None
    rows = await approval_rows(db_dsn, task_id)
    assert [row["status"] for row in rows] == ["pending"]
    assert (
        await fetchval(
            db_dsn,
            "select status from op_requests where task_id = $1",
            uuid.UUID(task_id),
        )
        == "pending_approval"
    )
    assert await fetchval(db_dsn, "select count(*) from executions") == 0


# ------------------------------ 2/3. 信号本身不能批准 ------------------------------


async def test_wakeup_signal_alone_cannot_approve(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    """审批仍 pending 时，{"approval_resume": true} 不得改变任何业务状态，也不失败。"""
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    with pytest.raises(ApprovalNotResolved) as excinfo:
        await run_task(task_id, wake_signal(), settings=settings)
    assert excinfo.value.code == "APPROVAL_NOT_RESOLVED"
    assert excinfo.value.details["reason"] == "APPROVAL_PENDING"

    state = await task_state(settings, task_id)
    assert state.status is TaskStatus.WAITING_APPROVAL
    assert state.pending.get("type") == "approval"
    assert state.error_code is None
    assert [row["status"] for row in await approval_rows(db_dsn, task_id)] == ["pending"]
    assert await fetchval(db_dsn, "select count(*) from executions") == 0


@pytest.mark.parametrize(
    "forged",
    [
        {"decision": "rejected", "approver_id": 1},
        {"decision": "timeout", "approver_id": 0},
        {"approval_resume": True, "decision": "approved", "approver_id": BOB},
        {},
    ],
)
async def test_forged_reject_and_timeout_cannot_decide(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any, forged: dict[str, Any]
) -> None:
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    with pytest.raises(ResumeSignalInvalid):
        await run_task(task_id, forged, settings=settings)

    assert [row["status"] for row in await approval_rows(db_dsn, task_id)] == ["pending"]
    assert (
        await fetchval(
            db_dsn, "select status from op_requests where task_id = $1", uuid.UUID(task_id)
        )
        == "pending_approval"
    )
    assert (await task_state(settings, task_id)).status is TaskStatus.WAITING_APPROVAL
    assert await fetchval(db_dsn, "select count(*) from executions") == 0


# ------------------------------ 4. 领域命令授权 ------------------------------


async def test_domain_command_enforces_authorization(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    """不经过 HTTP，直接调用领域命令也必须完成全部授权校验。"""
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    database = Database(settings)
    try:
        async with database.session() as session:
            approvals = await list_approvals(session, uuid.UUID(task_id))
            approval_id = approvals[0].id

        async def attempt(approver_id: int) -> None:
            async with database.session() as session:
                await wf.record_approval_decision(
                    session,
                    approval_id=approval_id,
                    approver_id=approver_id,
                    decision="approved",
                    comment="越权",
                    now=wf.business_now(settings),
                )

        # 非项目成员（grace 只在 proj-c）
        with pytest.raises(ForbiddenError) as not_member:
            await attempt(GRACE)
        assert not_member.value.code == "APPROVER_NOT_ALLOWED"
        assert not_member.value.details["approver_role"] is None

        # 角色不足（dave 是 proj-a 的 viewer，审批要求 maintainer）
        with pytest.raises(ForbiddenError) as low_role:
            await attempt(DAVE)
        assert low_role.value.code == "APPROVER_NOT_ALLOWED"
        assert low_role.value.details["required_role"] == UserRole.MAINTAINER.value

        # 审批人停用
        async with database.session() as session:
            await session.execute(
                update(User).where(User.id == ALICE).values(is_active=False)
            )
        try:
            with pytest.raises(ForbiddenError) as inactive:
                await attempt(ALICE)
            assert inactive.value.code == "APPROVER_NOT_ALLOWED"
            assert inactive.value.details["reason"] == "approver_inactive"
        finally:
            async with database.session() as session:
                await session.execute(
                    update(User).where(User.id == ALICE).values(is_active=True)
                )
    finally:
        await database.dispose()

    # 审批与申请都没有被改动
    assert [row["status"] for row in await approval_rows(db_dsn, task_id)] == ["pending"]
    assert (
        await fetchval(
            db_dsn, "select status from op_requests where task_id = $1", uuid.UUID(task_id)
        )
        == "pending_approval"
    )
    assert await approve_audit_count(db_dsn, task_id) == 0

    # 自审批：bob 是 proj-b 的 maintainer 且是本次申请申请人
    self_task = await create_task(
        settings, user_id=BOB, project_id=PROJ_B, text=STAGING_DEPLOY_TEXT
    )
    async with mcp_caller() as caller:
        await wait_for_approval(settings, self_task, caller)
    with pytest.raises(ForbiddenError) as self_approval:
        await approve(settings, self_task, approver_id=BOB, comment="自己批自己")
    assert self_approval.value.code == "SELF_APPROVAL_FORBIDDEN"
    assert [row["status"] for row in await approval_rows(db_dsn, self_task)] == ["pending"]


# ------------------------------ 5. 正常批准闭环 ------------------------------


async def test_approved_closes_loop_once(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)
        await approve(settings, task_id, approver_id=ALICE, comment="同意")
        result = await run_task(task_id, wake_signal(), settings=settings, tool_client=caller)

    assert result["status"] == "succeeded"
    assert result["verified"] is True
    assert result["approval"]["decision"] == "approved"
    assert result["approval"]["approver_id"] == ALICE
    assert result["approval"]["source"] == "database"
    rows = await approval_rows(db_dsn, task_id)
    assert [(row["status"], row["approver_id"]) for row in rows] == [("approved", ALICE)]
    assert await fetchval(db_dsn, "select count(*) from executions") == 1
    assert await approve_audit_count(db_dsn, task_id) == 1
    assert (
        await fetchval(
            db_dsn, "select status from op_requests where task_id = $1", uuid.UUID(task_id)
        )
        == "succeeded"
    )


# ------------------------------ 6. 正常拒绝闭环 ------------------------------


async def test_rejected_closes_loop_without_execution(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)
        await approve(settings, task_id, decision="rejected", approver_id=ALICE, comment="不允许")
        result = await run_task(task_id, wake_signal(), settings=settings, tool_client=caller)

    assert result["status"] == "failed"
    assert result["errors"][-1]["code"] == "APPROVAL_REJECTED"
    assert result["approval"]["decision"] == "rejected"
    assert await fetchval(db_dsn, "select count(*) from executions") == 0
    assert (
        await fetchval(
            db_dsn, "select status from op_requests where task_id = $1", uuid.UUID(task_id)
        )
        == "rejected"
    )


# ------------------------------ 7. 正常超时闭环 ------------------------------


async def test_timeout_uses_database_and_system_actor(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    """超时只能由 expire_approvals 迁移；恢复时审批人来自数据库（系统为 NULL）。"""
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    database = Database(settings)
    try:
        async with database.session() as session:
            await session.execute(
                update(Approval)
                .where(Approval.task_id == uuid.UUID(task_id))
                .values(expires_at=clock.now() - timedelta(hours=1))
            )
        async with database.session() as session:
            expired = await wf.expire_approvals(session, now=wf.business_now(settings))
    finally:
        await database.dispose()
    assert [item["task_id"] for item in expired] == [task_id]

    async with mcp_caller() as caller:
        result = await run_task(task_id, wake_signal(), settings=settings, tool_client=caller)

    assert result["status"] == "failed"
    assert result["errors"][-1]["code"] == "APPROVAL_TIMEOUT"
    assert result["approval"]["decision"] == "timeout"
    assert result["approval"]["approver_id"] is None
    rows = await approval_rows(db_dsn, task_id)
    assert rows[0]["status"] == "expired"
    assert rows[0]["approver_id"] is None
    assert await fetchval(db_dsn, "select count(*) from executions") == 0
    assert (
        await fetchval(
            db_dsn,
            "select count(*) from audit_logs where task_id = $1 and action = 'approval.expired'",
            uuid.UUID(task_id),
        )
        == 1
    )


# ------------------------------ 8. 重复恢复 ------------------------------


async def test_duplicate_resume_is_ignored_and_audited_once(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any, worker_settings: Any
) -> None:
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)
        await approve(settings, task_id, approver_id=ALICE)
        first = await run_task(task_id, wake_signal(), settings=settings, tool_client=caller)
    assert first["status"] == "succeeded"

    with pytest.raises(TaskNotResumable):
        await run_task(task_id, wake_signal(), settings=settings)

    from app.worker import tasks as worker_tasks

    summary = await asyncio.to_thread(worker_tasks.run_workflow, task_id, wake_signal())
    assert summary["skipped"] is True
    assert summary["reason"] == "TASK_NOT_RESUMABLE"

    assert await fetchval(db_dsn, "select count(*) from executions") == 1
    assert await approve_audit_count(db_dsn, task_id) == 1
    assert (await task_state(settings, task_id)).status is TaskStatus.SUCCEEDED


# ------------------------------ 9. 重复初始投递 ------------------------------


async def test_duplicate_initial_delivery_keeps_waiting_task(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any, worker_settings: Any
) -> None:
    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    with pytest.raises(TaskAlreadyStarted):
        await run_task(task_id, None, settings=settings)

    from app.worker import tasks as worker_tasks

    summary = await asyncio.to_thread(worker_tasks.run_workflow, task_id, None)
    assert summary["skipped"] is True
    assert summary["reason"] == "TASK_ALREADY_STARTED"

    state = await task_state(settings, task_id)
    assert state.status is TaskStatus.WAITING_APPROVAL
    assert state.pending.get("type") == "approval"
    assert state.error_code is None
    assert [row["status"] for row in await approval_rows(db_dsn, task_id)] == ["pending"]
    assert await fetchval(db_dsn, "select count(*) from executions") == 0
    # 仍在等待的任务可以被正常批准并恢复
    await approve(settings, task_id, approver_id=ALICE)
    async with mcp_caller() as caller:
        result = await run_task(task_id, wake_signal(), settings=settings, tool_client=caller)
    assert result["status"] == "succeeded"


# ------------------------------ 10. 状态不一致 fail-closed ------------------------------


async def test_inconsistent_approvals_fail_closed(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any, worker_settings: Any
) -> None:
    """pending+终态混合、不同终态混合都拒绝恢复，且不修正数据。"""
    from app.db.models.enums import RequestType

    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    uuid_task = uuid.UUID(task_id)
    database = Database(settings)
    try:
        async with database.session() as session:
            task = await session.get(Task, uuid_task)
            assert task is not None
            task.status = TaskStatus.WAITING_APPROVAL
            task.pending = {"type": "approval"}
            request_pending = OpRequest(
                request_no="REQ-INC-0001",
                task_id=uuid_task,
                type=RequestType.RESOURCE,
                project_id=PROJ_A,
                applicant_id=BOB,
                payload={"resource_type": "vm", "cpu": 1},
                payload_hash=uuid.uuid4().hex,
                status=RequestStatus.PENDING_APPROVAL,
                risk_level=2,
                approval_required=True,
                policy_report={},
            )
            request_done = OpRequest(
                request_no="REQ-INC-0002",
                task_id=uuid_task,
                type=RequestType.DEPLOY,
                project_id=PROJ_A,
                applicant_id=BOB,
                payload={"service_name": "order-service"},
                payload_hash=uuid.uuid4().hex,
                status=RequestStatus.PENDING_APPROVAL,
                risk_level=2,
                approval_required=True,
                policy_report={},
            )
            session.add_all([request_pending, request_done])
            await session.flush()
            now = clock.now()
            session.add_all(
                [
                    Approval(
                        request_id=request_pending.id,
                        task_id=uuid_task,
                        status=ApprovalStatus.PENDING,
                        required_role=UserRole.MAINTAINER,
                        expires_at=now + timedelta(hours=1),
                    ),
                    Approval(
                        request_id=request_done.id,
                        task_id=uuid_task,
                        status=ApprovalStatus.APPROVED,
                        required_role=UserRole.MAINTAINER,
                        expires_at=now + timedelta(hours=1),
                        decided_at=now,
                        approver_id=ALICE,
                        comment="同意",
                    ),
                ]
            )
    finally:
        await database.dispose()

    # pending + 终态混合
    with pytest.raises(ApprovalNotResolved) as pending_mix:
        await run_task(task_id, wake_signal(), settings=settings)
    assert pending_mix.value.details["reason"] == "APPROVAL_PENDING"
    assert sorted(row["status"] for row in await approval_rows(db_dsn, task_id)) == [
        "approved",
        "pending",
    ]

    from app.worker import tasks as worker_tasks

    summary = await asyncio.to_thread(worker_tasks.run_workflow, task_id, wake_signal())
    assert summary["skipped"] is True
    assert summary["reason"] == "APPROVAL_NOT_RESOLVED"

    # 不同终态混合
    async with database.session() as session:
        await session.execute(
            update(Approval)
            .where(Approval.task_id == uuid_task)
            .values(status=ApprovalStatus.APPROVED)
        )
        await session.execute(
            update(Approval)
            .where(Approval.task_id == uuid_task, Approval.comment == "同意")
            .values(status=ApprovalStatus.REJECTED)
        )
    with pytest.raises(ApprovalNotResolved) as terminal_mix:
        await run_task(task_id, wake_signal(), settings=settings)
    assert terminal_mix.value.details["reason"] == "APPROVAL_INCONSISTENT"

    # 数据没有被擅自修正，任务仍在等待、没有执行、没有失败
    state = await task_state(settings, task_id)
    assert state.status is TaskStatus.WAITING_APPROVAL
    assert state.error_code is None
    assert sorted(row["status"] for row in await approval_rows(db_dsn, task_id)) == [
        "approved",
        "rejected",
    ]
    assert await fetchval(db_dsn, "select count(*) from executions") == 0


# ------------------------------ 11. 真实异常仍失败收尾 ------------------------------


async def test_unexpected_exception_still_marks_task_failed(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只有识别出的失效投递被跳过；未预期异常仍写 failed + ERROR 事件。"""
    from app.db.models.enums import TaskEventType
    from app.worker import tasks as worker_tasks

    task_id = await create_task(settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT)
    async with mcp_caller() as caller:
        await wait_for_approval(settings, task_id, caller)

    async def boom(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("graph crashed")

    monkeypatch.setattr(worker_tasks, "run_task", boom)
    monkeypatch.setattr(worker_tasks, "_settings", lambda: settings)

    with pytest.raises(RuntimeError):
        await asyncio.to_thread(worker_tasks.run_workflow, task_id, wake_signal())

    state = await task_state(settings, task_id)
    assert state.status is TaskStatus.FAILED
    assert state.error_code == "RESUME_ERROR"
    assert state.finished_at is not None
    assert (
        await fetchval(
            db_dsn,
            "select count(*) from task_events where task_id = $1 and event_type = $2",
            uuid.UUID(task_id),
            TaskEventType.ERROR.value,
        )
        == 1
    )
    # 失败收尾不改写审批事实
    assert [row["status"] for row in await approval_rows(db_dsn, task_id)] == ["pending"]
