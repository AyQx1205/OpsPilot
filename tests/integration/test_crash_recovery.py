"""OPS-004-R1 崩溃恢复与 checkpoint 判定回归。

真实 PostgreSQL + 真实 LangGraph checkpointer + 真实 MCP 会话：
用故障注入模拟 Worker 在不同阶段崩溃，然后通过恢复扫描重新入队，
再由 `run_task` 接管，验证不会卡死、重复执行或复用旧澄清。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text, update

from app.agent import runner
from app.agent.runner import CheckpointMissing, run_task
from app.core import clock
from app.db.models.enums import (
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.workflow import Approval, Execution, OpRequest, Task
from app.db.repositories.workflow import ApprovalRepository, OpRequestRepository
from app.db.session import Database
from app.mcp.server import database as mcp_database
from app.services import lease_service as lease
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2
PROJ_A = 1
RESOURCE_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"
# 缺少 target_user，必然触发 clarify
CLARIFY_TEXT = "给项目 A 的同事开通部署权限"


class SimulatedCrash(BaseException):
    """模拟进程崩溃：不经过 Exception 分支，但仍会执行 runner 的 finally 清理。"""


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


async def create_task(
    settings: Any, *, text: str = RESOURCE_TEXT, status: TaskStatus = TaskStatus.QUEUED
) -> uuid.UUID:
    database = Database(settings)
    try:
        async with database.session() as session:
            task = Task(
                id=uuid.uuid4(),
                user_id=BOB,
                project_id=PROJ_A,
                input_text=text,
                status=status,
                action="run",
                action_version=1,
            )
            session.add(task)
            await session.flush()
            return task.id
    finally:
        await database.dispose()


async def crash_and_requeue(
    env: Database, settings: Any, monkeypatch: pytest.MonkeyPatch, task_id: uuid.UUID
) -> None:
    """把上次崩溃留下的 running 任务标记为租约过期，让恢复扫描放回 queued。"""
    async with env.session() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                status=TaskStatus.RUNNING,
                lease_owner="crashed-worker",
                lease_token="crashed-token",
                lease_expires_at=clock.now() - timedelta(seconds=1),
            )
        )
    from app.worker import tasks as worker_tasks

    stale = await worker_tasks._stale_tasks(settings)
    assert str(task_id) in {item[0] for item in stale}
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.QUEUED


async def wait_clarify(settings: Any, caller: Any) -> tuple[uuid.UUID, dict[str, Any]]:
    task_id = await create_task(settings, text=CLARIFY_TEXT)
    result = await run_task(str(task_id), settings=settings, tool_client=caller)
    interrupt = result.get("__interrupt__")
    assert interrupt, result
    value = interrupt[0].value
    assert value["type"] == "clarify"
    return task_id, value


async def consume(env: Database, task_id: uuid.UUID, values: dict[str, Any]) -> int:
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.clarify_token
        token = task.clarify_token
    async with env.session() as session:
        version = await lease.consume_clarify_token(
            session, task_id=task_id, resume_token=token, values=values
        )
    assert version
    return version


# ------------------------------ clarify ------------------------------


async def test_initial_run_crash_before_projection_recovers_by_projection(
    env: Database, settings: Any, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """初始运行已产生审批中断但未投影：扫描接管后直接投影，不重复跑图。"""
    task_id = await create_task(settings)
    async with mcp_caller() as caller:
        async def crash(*_: Any, **__: Any) -> Any:
            raise SimulatedCrash()

        monkeypatch.setattr(runner, "apply_graph_result", crash)
        with pytest.raises(SimulatedCrash):
            await run_task(str(task_id), settings=settings, tool_client=caller)
        monkeypatch.undo()

    await crash_and_requeue(env, settings, monkeypatch, task_id)

    async with mcp_caller() as caller:
        result = await run_task(
            str(task_id), action_version=1, settings=settings, tool_client=caller
        )

    assert result.get("__interrupt__")
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.WAITING_APPROVAL
        executions = await session.execute(
            text("select count(*) from executions where task_id = :t"),
            {"t": task_id},
        )
        assert executions.scalar_one() == 0


async def test_clarify_resume_before_checkpoint_write(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    """任务已 queued 但 checkpoint 仍停在原 clarify 中断：发送原 resume 正常恢复。"""
    async with mcp_caller() as caller:
        task_id, value = await wait_clarify(settings, caller)
        assert value["round"] == 1
        version = await consume(env, task_id, {"target_user": "carol"})

        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )

    # 澄清被消费后继续执行（可能进入审批或直接收尾），但没有再次澄清
    interrupt = result.get("__interrupt__")
    if interrupt is not None:
        assert interrupt[0].value["type"] == "approval"
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status in {
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
        }
        if task.status is TaskStatus.WAITING_APPROVAL:
            assert task.pending["type"] == "approval"
        else:
            assert task.pending == {}


async def test_crash_after_resume_projects_new_clarify_round(
    env: Database, settings: Any, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resume 已消费且图产生下一轮 clarify：投影新中断，旧 token 失效。"""
    async with mcp_caller() as caller:
        task_id, value = await wait_clarify(settings, caller)
        async with env.session() as session:
            task = await session.get(Task, task_id)
            assert task is not None and task.clarify_token
            old_token = task.clarify_token
        # 无效补充：缺失字段仍在，图会进入第 2 轮 clarify
        version = await consume(env, task_id, {"comment": "无有效字段"})

        async def crash(*_: Any, **__: Any) -> Any:
            raise SimulatedCrash()

        monkeypatch.setattr(runner, "apply_graph_result", crash)
        with pytest.raises(SimulatedCrash):
            await run_task(
                str(task_id), action_version=version, settings=settings, tool_client=caller
            )
        monkeypatch.undo()

        await crash_and_requeue(env, settings, monkeypatch, task_id)

        # 接管时 checkpoint 已推进到第 2 轮：必须投影而不是再次发送旧 resume
        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )

    assert result.get("__interrupt__")
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.WAITING_INPUT
        assert task.pending["type"] == "clarify"
        assert task.pending["round"] == 2
        assert task.clarify_token not in (None, old_token)
        executions = await session.execute(
            text(
                "select count(*) from executions where task_id = :t"
            ),
            {"t": task_id},
        )
        assert executions.scalar_one() == 0


async def test_clarify_without_checkpoint_fails_closed(
    env: Database, settings: Any
) -> None:
    """恢复动作完全没有 checkpoint：明确失败，不执行图。"""
    task_id = await create_task(settings)
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.action = "clarify_resume"
        task.action_version = 1
        task.clarify_input = {"target_user": "carol"}
        task.pending = {"type": "clarify", "round": 1, "resume_token": "old"}

    with pytest.raises(CheckpointMissing):
        await run_task(str(task_id), action_version=1, settings=settings)

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.FAILED
        assert task.error_code == "CHECKPOINT_MISSING"


# ------------------------------ approval ------------------------------


async def approval_queued(
    env: Database, settings: Any, caller: Any
) -> tuple[uuid.UUID, int]:
    task_id = await create_task(settings)
    result = await run_task(str(task_id), settings=settings, tool_client=caller)
    assert result.get("__interrupt__")
    assert result["__interrupt__"][0].value["type"] == "approval"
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
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.QUEUED
        return task_id, int(task.action_version)


async def test_approval_resume_before_checkpoint_write(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    async with mcp_caller() as caller:
        task_id, version = await approval_queued(env, settings, caller)
        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )

    assert result["status"] == "succeeded", result.get("errors")
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.SUCCEEDED
        execution = await session.execute(
            text(
                "select status from executions where task_id = :t"
            ),
            {"t": task_id},
        )
        assert execution.scalar_one() == "succeeded"


async def test_crash_mid_execute_after_resume_continues_without_new_command(
    env: Database, settings: Any, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resume 已消费、图停在 execute：接管用 None 继续，不重复发送 resume。"""
    from app.agent.nodes import execution as execution_node

    async with mcp_caller() as caller:
        task_id, version = await approval_queued(env, settings, caller)

        async def crash(*_: Any, **__: Any) -> None:
            raise SimulatedCrash()

        monkeypatch.setattr(execution_node.wf, "finish_step", crash)
        with pytest.raises(SimulatedCrash):
            await run_task(
                str(task_id), action_version=version, settings=settings, tool_client=caller
            )
        monkeypatch.undo()

        await crash_and_requeue(env, settings, monkeypatch, task_id)

    # 崩溃可能破坏内存 MCP 会话，接管时使用新的会话
    async with mcp_caller() as caller:
        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )

    assert result["status"] == "succeeded", result.get("errors")
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.SUCCEEDED
        rows = (
            await session.execute(
                text(
                    "select status, count(*) from executions where task_id = :t group by status"
                ),
                {"t": task_id},
            )
        ).all()
        assert rows == [("succeeded", 1)]


async def test_crash_before_projection_at_end_projects_without_reexecution(
    env: Database, settings: Any, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """图已到 END 但任务未投影：接管后直接幂等投影，不产生第二次执行。"""
    async with mcp_caller() as caller:
        task_id, version = await approval_queued(env, settings, caller)

        async def crash(*_: Any, **__: Any) -> Any:
            raise SimulatedCrash()

        monkeypatch.setattr(runner, "apply_graph_result", crash)
        with pytest.raises(SimulatedCrash):
            await run_task(
                str(task_id), action_version=version, settings=settings, tool_client=caller
            )
        monkeypatch.undo()

        await crash_and_requeue(env, settings, monkeypatch, task_id)

        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )

    assert result["status"] == "succeeded"
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.SUCCEEDED
        executions = (
            await session.execute(
                text(
                    "select count(*) from executions where task_id = :t"
                ),
                {"t": task_id},
            )
        ).scalar_one()
        assert executions == 1


# ------------------------------ 终态收尾矩阵 ------------------------------


async def test_terminal_finalize_cancels_pending_approval_and_unattempted_request(
    env: Database, settings: Any
) -> None:
    """任务失败时：成功执行对应申请保持 succeeded，未尝试申请 cancelled，pending 审批 cancelled。"""
    from app.services.task_service import apply_graph_result

    task_id = await create_task(settings, status=TaskStatus.WAITING_APPROVAL)
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.pending = {"type": "approval"}
        executed = OpRequest(
            request_no=f"REQ-CRASH-{uuid.uuid4().hex[:6]}",
            task_id=task_id,
            type=RequestType.RESOURCE,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"resource_type": "vm"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.APPROVED,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        unattempted = OpRequest(
            request_no=f"REQ-CRASH-{uuid.uuid4().hex[:6]}",
            task_id=task_id,
            type=RequestType.PERMISSION,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"target_user": "carol", "codes": ["deploy.trigger"]},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.APPROVED,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add_all([executed, unattempted])
        await session.flush()
        session.add_all(
            [
                Approval(
                    request_id=executed.id,
                    task_id=task_id,
                    status=ApprovalStatus.APPROVED,
                    required_role=UserRole.MAINTAINER,
                    expires_at=clock.now() + timedelta(hours=1),
                    decided_at=clock.now(),
                    approver_id=ALICE,
                ),
                Approval(
                    request_id=unattempted.id,
                    task_id=task_id,
                    status=ApprovalStatus.PENDING,
                    required_role=UserRole.MAINTAINER,
                    expires_at=clock.now() + timedelta(hours=1),
                ),
            ]
        )
        session.add(
            Execution(
                task_id=task_id,
                request_id=executed.id,
                step_no=1,
                tool_name="create_resource_request",
                idempotency_key=f"k-{uuid.uuid4().hex}",
                status=ExecutionStatus.SUCCEEDED,
            )
        )

    async with env.session() as session:
        await apply_graph_result(
            session,
            task_id=task_id,
            result={"status": "failed", "errors": [{"code": "VERIFY_FAILED", "message": "回读失败"}]},
        )

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.FAILED
        requests = {
            row.id: row.status
            for row in await OpRequestRepository(session).list_by_task(task_id)
        }
        assert requests[executed.id] is RequestStatus.SUCCEEDED
        assert requests[unattempted.id] is RequestStatus.CANCELLED
        approvals = {
            row.request_id: row.status
            for row in await ApprovalRepository(session).list_by_task(task_id)
        }
        assert approvals[executed.id] is ApprovalStatus.APPROVED
        assert approvals[unattempted.id] is ApprovalStatus.CANCELLED


async def test_task_success_does_not_fake_request_success(
    env: Database, settings: Any
) -> None:
    """任务 succeeded 时，没有成功 Execution 的申请只能是 cancelled。"""
    from app.services.task_service import apply_graph_result

    task_id = await create_task(settings, status=TaskStatus.WAITING_APPROVAL)
    async with env.session() as session:
        request = OpRequest(
            request_no=f"REQ-NOEXEC-{uuid.uuid4().hex[:6]}",
            task_id=task_id,
            type=RequestType.RESOURCE,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"resource_type": "vm"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.APPROVED,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add(request)
        await session.flush()
        request_id = request.id

    async with env.session() as session:
        await apply_graph_result(
            session,
            task_id=task_id,
            result={"status": "succeeded", "final_answer": "ok", "verified": True},
        )

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.SUCCEEDED
        request = await session.get(OpRequest, request_id)
        assert request is not None
        assert request.status is RequestStatus.CANCELLED


async def test_policy_block_marks_open_request_failed(
    env: Database, settings: Any
) -> None:
    """执行前策略阻断：申请明确未执行，终态 failed（不是 cancelled）。"""
    from app.services.task_service import apply_graph_result

    task_id = await create_task(settings, status=TaskStatus.WAITING_APPROVAL)
    async with env.session() as session:
        request = OpRequest(
            request_no=f"REQ-POLICY-{uuid.uuid4().hex[:6]}",
            task_id=task_id,
            type=RequestType.DEPLOY,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"service_name": "order-service", "env": "prod"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.APPROVED,
            risk_level=3,
            approval_required=True,
            policy_report={},
        )
        session.add(request)
        await session.flush()
        request_id = request.id

    async with env.session() as session:
        await apply_graph_result(
            session,
            task_id=task_id,
            result={
                "status": "failed",
                "errors": [{"code": "POLICY_DENIED", "message": "策略拒绝"}],
            },
        )

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.FAILED
        request = await session.get(OpRequest, request_id)
        assert request is not None
        assert request.status is RequestStatus.FAILED


async def test_snapshot_read_error_requeues_without_execution_or_failure(
    env: Database, settings: Any, mcp_caller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """checkpoint 读取异常：不执行图、不判失败、租约回 queued，可重试恢复。"""
    async with mcp_caller() as caller:
        task_id, version = await approval_queued(env, settings, caller)

        async def broken(*_: Any, **__: Any) -> Any:
            raise RuntimeError("checkpoint database unavailable")

        monkeypatch.setattr(runner, "_snapshot", broken)
        with pytest.raises(runner.SnapshotUnavailable):
            await run_task(
                str(task_id), action_version=version, settings=settings, tool_client=caller
            )
        monkeypatch.undo()

        async with env.session() as session:
            task = await session.get(Task, task_id)
            assert task is not None
            assert task.status is TaskStatus.QUEUED
            assert task.action == "approval_resume"
            assert task.action_version == version
            assert task.lease_token is None
            count = await session.execute(
                text("select count(*) from executions where task_id = :t"),
                {"t": task_id},
            )
            assert count.scalar_one() == 0

        # 同一 thread 恢复读取后继续，不重置/重放已完成的节点
        result = await run_task(
            str(task_id), action_version=version, settings=settings, tool_client=caller
        )

    assert result["status"] == "succeeded"
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.SUCCEEDED
        count = await session.execute(
            text("select count(*) from executions where task_id = :t"),
            {"t": task_id},
        )
        assert count.scalar_one() == 1


async def test_terminal_task_rejects_approval_command(
    env: Database, settings: Any
) -> None:
    """已终结任务 + 残留 pending 审批：审批命令必须 409，不能把任务重新打开。"""
    from app.core.errors import ConflictError

    task_id = await create_task(settings, status=TaskStatus.FAILED)
    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.pending = {"type": "approval"}
        request = OpRequest(
            request_no=f"REQ-TERM-{uuid.uuid4().hex[:6]}",
            task_id=task_id,
            type=RequestType.RESOURCE,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"resource_type": "vm"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.PENDING_APPROVAL,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add(request)
        await session.flush()
        approval = Approval(
            request_id=request.id,
            task_id=task_id,
            status=ApprovalStatus.PENDING,
            required_role=UserRole.MAINTAINER,
            expires_at=clock.now() + timedelta(hours=1),
        )
        session.add(approval)
        await session.flush()
        approval_id = approval.id

    async with env.session() as session:
        with pytest.raises(ConflictError) as excinfo:
            await wf.record_approval_decision(
                session,
                approval_id=approval_id,
                approver_id=ALICE,
                decision="approved",
                comment="不应生效",
                now=wf.business_now(settings),
            )
    assert excinfo.value.code == "TASK_NOT_WAITING_APPROVAL"

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.FAILED
        assert task.action != "approval_resume"
        approval = await session.get(Approval, approval_id)
        assert approval is not None and approval.status is ApprovalStatus.PENDING


async def test_partial_success_cancels_unattempted_requests(
    env: Database, settings: Any
) -> None:
    """多步骤部分成功后：已执行申请 succeeded，未尝试的后续申请 cancelled。"""
    from app.services.task_service import apply_graph_result

    task_id = await create_task(settings, status=TaskStatus.WAITING_APPROVAL)
    async with env.session() as session:
        requests = []
        for index in range(3):
            request = OpRequest(
                request_no=f"REQ-PART-{index}-{uuid.uuid4().hex[:6]}",
                task_id=task_id,
                type=RequestType.RESOURCE,
                project_id=PROJ_A,
                applicant_id=BOB,
                payload={"resource_type": "vm"},
                payload_hash=uuid.uuid4().hex,
                status=RequestStatus.APPROVED,
                risk_level=2,
                approval_required=True,
                policy_report={},
            )
            session.add(request)
            requests.append(request)
        await session.flush()
        session.add(
            Execution(
                task_id=task_id,
                request_id=requests[0].id,
                step_no=1,
                tool_name="create_resource_request",
                idempotency_key=f"partial-{uuid.uuid4().hex}",
                status=ExecutionStatus.SUCCEEDED,
            )
        )

    async with env.session() as session:
        await apply_graph_result(
            session,
            task_id=task_id,
            result={
                "status": "failed",
                "errors": [{"code": "VERIFY_FAILED", "message": "回读失败"}],
            },
        )

    async with env.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status is TaskStatus.FAILED
        statuses = [
            (await session.get(OpRequest, request.id)).status for request in requests
        ]
        assert statuses[0] is RequestStatus.SUCCEEDED
        assert statuses[1] is RequestStatus.CANCELLED
        assert statuses[2] is RequestStatus.CANCELLED
