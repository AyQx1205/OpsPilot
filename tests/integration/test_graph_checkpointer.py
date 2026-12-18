"""检查点持久化测试：验证换一个图实例（模拟进程重启）后仍能续跑。

阶段六起工作流需要数据库与 MCP 工具，因此这里使用种子数据 + 内存 MCP 会话；
检查点仍然落在真实 PostgreSQL，换实例续跑的能力不受影响。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.agent.runner import APPROVAL_RESUME_SIGNAL, pending_interrupt, run_task
from app.core import clock
from app.core.clock import FrozenClock
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.repositories.workflow import ApprovalRepository
from app.db.session import Database
from app.mcp.server import database as mcp_database
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

BOB, ALICE, PROJ_A = 2, 1, 1
INPUT_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"
WINDOW_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


async def create_task(settings: Any) -> str:
    database = Database(settings)
    try:
        async with database.session() as session:
            task = Task(
                id=uuid.uuid4(),
                user_id=BOB,
                project_id=PROJ_A,
                input_text=INPUT_TEXT,
                status=TaskStatus.QUEUED,
            )
            session.add(task)
            await session.flush()
            return str(task.id)
    finally:
        await database.dispose()


async def decide(settings: Any, task_id: str, *, approver_id: int) -> None:
    database = Database(settings)
    try:
        async with database.session() as session:
            approvals = list(
                await ApprovalRepository(session).list_by_task(uuid.UUID(task_id))
            )
            assert approvals
            await wf.record_approval_decision(
                session,
                approval_id=approvals[0].id,
                approver_id=approver_id,
                decision="approved",
                comment="同意",
                now=wf.business_now(settings),
            )
    finally:
        await database.dispose()


async def test_resume_after_new_graph_instance(
    settings: Any, clean_db: None, mcp_caller: Any
) -> None:
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)
    previous = clock.default_clock()
    clock.set_default_clock(FrozenClock(WINDOW_NOW))
    try:
        task_id = await create_task(settings)

        async with mcp_caller() as caller:
            first = await run_task(task_id, settings=settings, tool_client=caller)
            interrupt = pending_interrupt(first)
            assert interrupt is not None
            assert interrupt["type"] == "approval"
            assert first["intent"] == "resource_request"

            # 决定先落库，再发固定唤醒信号；第二次调用会重建图与 checkpointer，相当于进程重启
            await decide(settings, task_id, approver_id=ALICE)
            second = await run_task(
                task_id,
                dict(APPROVAL_RESUME_SIGNAL),
                settings=settings,
                tool_client=caller,
            )

        assert second["status"] == "succeeded"
        assert second["intent"] == "resource_request"
        assert len(second["step_results"]) == 1
        assert second["approval"]["decision"] == "approved"
    finally:
        clock.set_default_clock(previous)
        mcp_database.clear_session_factory()
        await database.dispose()
