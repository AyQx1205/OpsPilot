"""阶段六端到端测试：策略判定 → 申请单 → 审批中断 → 恢复 → MCP 执行 → 台账。

使用真实数据库（种子数据）+ 真实策略引擎 + 内存 MCP 会话（工具逻辑与生产一致），
并把可注入时钟固定在常规变更窗口内，保证用例与运行时间无关。

审批决定一律通过领域命令写入数据库，恢复只发固定唤醒信号——队列不携带决定。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import pytest

from app.agent.runner import APPROVAL_RESUME_SIGNAL, pending_interrupt, run_task
from app.core import clock
from app.core.clock import FrozenClock
from app.core.errors import ConflictError
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.repositories.workflow import ApprovalRepository
from app.db.session import Database
from app.mcp.server import database as mcp_database
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, DAVE, ERIN = 1, 2, 4, 5
PROJ_A, PROJ_B, PROJ_C = 1, 2, 3

BUSINESS_TZ = ZoneInfo("Asia/Shanghai")
WINDOW_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=BUSINESS_TZ)  # 周二，窗口内
SATURDAY = datetime(2026, 12, 19, 12, 0, tzinfo=BUSINESS_TZ)  # 周六，窗口外

RESOURCE_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"
PROD_DEPLOY_TEXT = "把项目 C 的 order-service 部署到生产，版本 v1.4.1"
STAGING_DEPLOY_TEXT = "把项目 B 的 order-service 部署到 staging，版本 v1.4.2"
PERMISSION_TEXT = "给 erin 开通项目 B 的部署权限"


@pytest.fixture
async def env(settings: Any, clean_db: None) -> Any:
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


async def decide(
    settings: Any,
    task_id: str,
    *,
    decision: str = "approved",
    approver_id: int = ALICE,
    comment: str = "同意",
) -> dict[str, Any]:
    """以授权审批人的身份通过领域命令写库（不经过 HTTP）。"""
    database = Database(settings)
    try:
        async with database.session() as session:
            approvals = list(
                await ApprovalRepository(session).list_by_task(uuid.UUID(task_id))
            )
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


def wake_signal() -> dict[str, Any]:
    """恢复消息只表示"决定已落库，请恢复"。"""
    return dict(APPROVAL_RESUME_SIGNAL)


async def test_resource_request_requires_approval_then_executes(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(
        settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT
    )

    async with mcp_caller() as caller:
        first = await run_task(task_id, settings=settings, tool_client=caller)
        interrupt = pending_interrupt(first)
        assert interrupt is not None
        assert interrupt["type"] == "approval"
        assert interrupt["risk_level"] == 2
        assert first["policy"]["decision"] == "need_approval"

        # 审批前：申请单 pending_approval、审批单 pending、没有任何执行台账
        status_row = await fetch(
            db_dsn, "select status from op_requests where task_id = $1", uuid.UUID(task_id)
        )
        assert [row["status"] for row in status_row] == ["pending_approval"]
        assert (
            await fetchval(
                db_dsn,
                "select count(*) from approvals where task_id = $1 and status = 'pending'",
                uuid.UUID(task_id),
            )
            == 1
        )
        assert await fetchval(db_dsn, "select count(*) from executions") == 0

        await decide(settings, task_id, approver_id=ALICE, comment="同意")
        second = await run_task(
            task_id, wake_signal(), settings=settings, tool_client=caller
        )
        assert second["status"] == "succeeded"
        assert second["verified"] is True
        assert len(second["step_results"]) == 1
        assert second["step_results"][0]["tool"] == "create_resource_request"

        executions = await fetch(
            db_dsn, "select step_no, tool_name, status, attempt from executions order by id"
        )
        assert [
            (row["step_no"], row["tool_name"], row["status"], row["attempt"])
            for row in executions
        ] == [(1, "create_resource_request", "succeeded", 1)]
        assert (
            await fetchval(
                db_dsn,
                "select status from op_requests where task_id = $1",
                uuid.UUID(task_id),
            )
            == "succeeded"
        )

        # MCP 侧副作用真实发生：proj-a 已分配 vm 从 2 台变为 3 台
        allocated = await caller.call_tool(
            "query_resource",
            {"actor": BOB, "project_id": PROJ_A, "resource_type": "vm", "status": "allocated"},
        )
        assert allocated["total"] == 3


async def test_viewer_request_is_denied_without_side_effects(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(
        settings, user_id=DAVE, project_id=PROJ_A, text=RESOURCE_TEXT
    )
    async with mcp_caller() as caller:
        result = await run_task(task_id, settings=settings, tool_client=caller)

    assert "__interrupt__" not in result or not result.get("__interrupt__")
    assert result["status"] == "failed"
    assert result["errors"][-1]["code"] == "ROLE_NOT_ALLOWED"
    assert await fetchval(db_dsn, "select count(*) from op_requests") == 0
    assert await fetchval(db_dsn, "select count(*) from approvals") == 0
    assert await fetchval(db_dsn, "select count(*) from executions") == 0

    task_row = await fetch(
        db_dsn, "select status, error_code from tasks where id = $1", uuid.UUID(task_id)
    )
    assert task_row[0]["status"] == "failed"
    assert task_row[0]["error_code"] == "ROLE_NOT_ALLOWED"


async def test_resume_twice_executes_only_once(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(
        settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT
    )
    async with mcp_caller() as caller:
        await run_task(task_id, settings=settings, tool_client=caller)
        await decide(settings, task_id, approver_id=ALICE, comment="同意")
        first = await run_task(
            task_id, wake_signal(), settings=settings, tool_client=caller
        )
        assert first["status"] == "succeeded"

        # 重复恢复：任务已终态，信号被安全忽略，不产生第二次执行
        with pytest.raises(ConflictError):
            await run_task(
                task_id, wake_signal(), settings=settings, tool_client=caller
            )
        assert await fetchval(db_dsn, "select count(*) from executions") == 1
        assert await fetchval(
            db_dsn,
            "select count(*) from resources where project_id = $1 and type = 'vm' "
            "and status = 'allocated'",
            PROJ_A,
        ) == 3


async def test_prod_deploy_without_rollback_is_denied(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(
        settings, user_id=BOB, project_id=PROJ_C, text=PROD_DEPLOY_TEXT
    )
    async with mcp_caller() as caller:
        result = await run_task(task_id, settings=settings, tool_client=caller)

    assert result["status"] == "failed"
    assert result["errors"][-1]["code"] == "ROLLBACK_REQUIRED"
    assert await fetchval(db_dsn, "select count(*) from op_requests") == 0
    assert await fetchval(db_dsn, "select count(*) from executions") == 0


async def test_deploy_outside_window_is_denied(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    clock.set_default_clock(FrozenClock(SATURDAY))
    task_id = await create_task(
        settings, user_id=BOB, project_id=PROJ_B, text=STAGING_DEPLOY_TEXT
    )
    async with mcp_caller() as caller:
        result = await run_task(task_id, settings=settings, tool_client=caller)

    assert result["status"] == "failed"
    assert result["errors"][-1]["code"] == "OUT_OF_CHANGE_WINDOW"
    assert await fetchval(db_dsn, "select count(*) from op_requests") == 0


async def test_rejected_approval_stops_execution(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(
        settings, user_id=ALICE, project_id=PROJ_B, text=PERMISSION_TEXT
    )
    async with mcp_caller() as caller:
        first = await run_task(task_id, settings=settings, tool_client=caller)
        interrupt = pending_interrupt(first)
        assert interrupt is not None and interrupt["type"] == "approval"
        assert interrupt["risk_level"] == 2

        await decide(settings, task_id, decision="rejected", approver_id=BOB, comment="不允许")
        second = await run_task(
            task_id, wake_signal(), settings=settings, tool_client=caller
        )

    assert second["status"] == "failed"
    assert second["errors"][-1]["code"] == "APPROVAL_REJECTED"
    assert await fetchval(db_dsn, "select count(*) from executions") == 0
    assert (
        await fetchval(
            db_dsn,
            "select status from op_requests where task_id = $1",
            uuid.UUID(task_id),
        )
        == "rejected"
    )
    assert (
        await fetchval(
            db_dsn,
            "select count(*) from permissions where user_id = $1 and permission_code = 'deploy.trigger'",
            ERIN,
        )
        == 0
    )


async def test_permission_request_executes_after_approval(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    """权限申请正常流程：规范化 payload → 审批 → grant_permission → 回读。"""
    task_id = await create_task(
        settings, user_id=ALICE, project_id=PROJ_B, text=PERMISSION_TEXT
    )
    async with mcp_caller() as caller:
        first = await run_task(task_id, settings=settings, tool_client=caller)
        interrupt = pending_interrupt(first)
        assert interrupt is not None and interrupt["type"] == "approval"

        await decide(settings, task_id, approver_id=BOB, comment="同意")
        second = await run_task(
            task_id, wake_signal(), settings=settings, tool_client=caller
        )

    assert second["status"] == "succeeded"
    assert second["verified"] is True
    assert second["step_results"][0]["tool"] == "grant_permission"
    payload_codes = json.loads(
        await fetchval(
            db_dsn,
            "select payload->>'codes' from op_requests where task_id = $1",
            uuid.UUID(task_id),
        )
    )
    assert payload_codes == ["deploy.trigger"]
    assert (
        await fetchval(
            db_dsn,
            "select count(*) from permissions where project_id = $1 and user_id = $2 "
            "and permission_code = 'deploy.trigger' and status = 'active'",
            PROJ_B,
            ERIN,
        )
        == 1
    )


async def test_staging_deploy_executes_inside_window(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    """业务三：窗口内 staging 部署，审批通过后由 MCP 触发并更新版本。"""
    task_id = await create_task(
        settings, user_id=BOB, project_id=PROJ_B, text=STAGING_DEPLOY_TEXT
    )
    async with mcp_caller() as caller:
        first = await run_task(task_id, settings=settings, tool_client=caller)
        interrupt = pending_interrupt(first)
        assert interrupt is not None and interrupt["type"] == "approval"

        await decide(settings, task_id, approver_id=ALICE, comment="同意")
        second = await run_task(
            task_id, wake_signal(), settings=settings, tool_client=caller
        )

    assert second["status"] == "succeeded"
    assert second["verified"] is True
    assert second["step_results"][0]["tool"] == "trigger_deploy"
    assert (
        await fetchval(
            db_dsn,
            "select current_version from deployments where project_id = $1 "
            "and service_name = 'order-service' and env = 'staging'",
            PROJ_B,
        )
        == "v1.4.2"
    )


async def test_expired_approval_ends_as_timeout(
    env: Any, settings: Any, db_dsn: str, mcp_caller: Any
) -> None:
    task_id = await create_task(
        settings, user_id=BOB, project_id=PROJ_A, text=RESOURCE_TEXT
    )
    async with mcp_caller() as caller:
        first = await run_task(task_id, settings=settings, tool_client=caller)
        assert pending_interrupt(first) is not None

        conn = await asyncpg.connect(db_dsn)
        try:
            # 与冻结时钟保持一致：用被测业务时间而不是真实时间，避免用例随运行日期漂移
            past = clock.now().astimezone(UTC) - timedelta(hours=1)
            await conn.execute(
                "update approvals set expires_at = $1 where task_id = $2",
                past,
                uuid.UUID(task_id),
            )
        finally:
            await conn.close()

        expired = await _expire(settings)
        assert [item["task_id"] for item in expired] == [task_id]
        assert (
            await fetchval(
                db_dsn,
                "select status from approvals where task_id = $1",
                uuid.UUID(task_id),
            )
            == "expired"
        )

        second = await run_task(
            task_id, wake_signal(), settings=settings, tool_client=caller
        )

    assert second["status"] == "failed"
    assert second["errors"][-1]["code"] == "APPROVAL_TIMEOUT"
    assert await fetchval(db_dsn, "select count(*) from executions") == 0
    assert (
        await fetchval(
            db_dsn,
            "select status from op_requests where task_id = $1",
            uuid.UUID(task_id),
        )
        == "expired"
    )


async def _expire(settings: Any) -> list[dict[str, Any]]:
    database = Database(settings)
    try:
        async with database.session() as session:
            return await wf.expire_approvals(session, now=wf.business_now(settings))
    finally:
        await database.dispose()
