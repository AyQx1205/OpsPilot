"""审批并发与变更单闭环回归。

对应自检清单 #13（整单审批/过期竞争）与 #15（MCP 变更单缺审批单）。
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from typing import Any

import pytest
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy import select

from app.core import clock
from app.core.config import Settings
from app.core.errors import ConflictError
from app.db.models.enums import (
    ApprovalStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.repositories.workflow import mark_request_status
from app.db.session import Database
from app.mcp.auth import DEV_USER_TOKEN_SECRET, mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2
PROJ_A = 1


class Caller:
    """内存 MCP 会话：保留 JSON 信封以便断言。"""

    def __init__(self) -> None:
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> Caller:
        self._stack = AsyncExitStack()
        self._session = await self._stack.enter_async_context(
            create_connected_server_and_client_session(mcp)
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._stack is not None
        await self._stack.aclose()

    async def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        actor = arguments.get("actor")
        if isinstance(actor, int) and "actor_token" not in arguments:
            arguments["actor_token"] = mint_user_token(
                actor, tool=name, secret=DEV_USER_TOKEN_SECRET
            )
        assert self._session is not None
        payload = (await self._session.call_tool(name, arguments)).structuredContent
        assert isinstance(payload, dict), f"{name} 返回结构异常"
        return payload


@pytest.fixture
async def database(settings: Settings, clean_db: None) -> Any:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
    try:
        yield db
    finally:
        await db.dispose()


async def _create_task(database: Database) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                input_text="审批并发回归",
                status=TaskStatus.WAITING_APPROVAL,
            )
        )
    return task_id


async def _create_pending_approval(
    database: Database, *, expires_at: datetime
) -> tuple[uuid.UUID, int, int]:
    task_id = await _create_task(database)
    async with database.session() as session:
        request = OpRequest(
            request_no=f"REQ-CONC-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            type=RequestType.RESOURCE,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={
                "resource_type": "vm",
                "cpu": 4,
                "memory_gb": 8,
                "disk_gb": 100,
                "count": 1,
                "env": "staging",
            },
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
            expires_at=expires_at,
        )
        session.add(approval)
        await session.flush()
        request_id = int(request.id)
        approval_id = int(approval.id)
    return task_id, request_id, approval_id


async def _states(database: Database, request_id: int, approval_id: int) -> tuple[Any, Any]:
    async with database.session() as session:
        approval = await session.get(Approval, approval_id)
        request = await session.get(OpRequest, request_id)
        assert approval is not None and request is not None
        return approval.status, request.status


async def test_approve_and_expire_only_one_wins(
    database: Database, settings: Settings
) -> None:
    """同一张过期审批单被并发 approve/expire：只有过期能落地，状态不回退。"""
    now = clock.now()
    task_id, request_id, approval_id = await _create_pending_approval(
        database, expires_at=now - timedelta(minutes=1)
    )

    async def decide() -> dict[str, Any]:
        async with database.session() as session:
            return await wf.decide_task(
                session,
                task_id=task_id,
                decision="approved",
                approver_id=ALICE,
                comment="同意",
                now=now,
                expected_approval_id=approval_id,
            )

    async def expire() -> list[dict[str, Any]]:
        async with database.session() as session:
            return await wf.expire_approvals(session, now=now)

    decide_result, expire_result = await asyncio.gather(
        decide(), expire(), return_exceptions=True
    )

    assert isinstance(decide_result, ConflictError)
    assert decide_result.code in {"APPROVAL_EXPIRED", "APPROVAL_ALREADY_DECIDED"}
    assert isinstance(expire_result, list)
    assert len(expire_result) == 1

    approval_status, request_status = await _states(database, request_id, approval_id)
    assert approval_status is ApprovalStatus.EXPIRED
    assert request_status is RequestStatus.EXPIRED


async def test_expire_skips_unexpired_approval(
    database: Database, settings: Settings
) -> None:
    now = clock.now()
    _, request_id, approval_id = await _create_pending_approval(
        database, expires_at=now + timedelta(hours=1)
    )

    async with database.session() as session:
        result = await wf.expire_approvals(session, now=now)

    assert result == []
    approval_status, request_status = await _states(database, request_id, approval_id)
    assert approval_status is ApprovalStatus.PENDING
    assert request_status is RequestStatus.PENDING_APPROVAL


async def test_mark_request_status_does_not_regress(database: Database) -> None:
    """条件更新：已执行完成的申请单不能被迟到的过期操作改写。"""
    now = clock.now()
    _, request_id, _ = await _create_pending_approval(
        database, expires_at=now + timedelta(hours=1)
    )

    async with database.session() as session:
        moved = await mark_request_status(
            session,
            [request_id],
            RequestStatus.SUCCEEDED,
            expected=(RequestStatus.PENDING_APPROVAL,),
        )
    assert moved == 1

    async with database.session() as session:
        blocked = await mark_request_status(
            session,
            [request_id],
            RequestStatus.EXPIRED,
            expected=(RequestStatus.PENDING_APPROVAL,),
        )
    assert blocked == 0

    async with database.session() as session:
        request = await session.get(OpRequest, request_id)
        assert request is not None
        assert request.status is RequestStatus.SUCCEEDED


async def test_create_change_request_creates_pending_approval(
    database: Database,
) -> None:
    """#15：MCP 登记的变更单必须同时生成待审批单，避免永久阻塞。"""
    task_id = await _create_task(database)
    arguments = {
        "actor": BOB,
        "task_id": str(task_id),
        "project_id": PROJ_A,
        "service_name": "order-service",
        "env": "staging",
        "version": "v1.4.2",
        "reason": "例行发布",
        "idempotency_key": "change-with-approval-01",
    }

    mcp_database.use_session_factory(database.session_factory)
    try:
        async with Caller() as caller:
            created = await caller.call("create_change_request", **arguments)
            replay = await caller.call("create_change_request", **arguments)
    finally:
        mcp_database.clear_session_factory()

    assert created["ok"] is True, created
    assert replay["ok"] is True, replay
    assert replay["meta"]["replayed"] is True
    change_id = created["data"]["change_id"]

    async with database.session() as session:
        change = await session.get(OpRequest, change_id)
        assert change is not None
        assert change.status is RequestStatus.PENDING_APPROVAL
        approvals = (
            await session.scalars(select(Approval).where(Approval.request_id == change_id))
        ).all()
        assert len(approvals) == 1
        approval = approvals[0]
        assert approval.status is ApprovalStatus.PENDING
        assert approval.required_role is UserRole.MAINTAINER
        assert approval.expires_at > clock.now()

        result = await wf.decide_task(
            session,
            task_id=task_id,
            decision="approved",
            approver_id=ALICE,
            comment="同意",
            now=clock.now(),
            expected_approval_id=approval.id,
        )
        await session.refresh(change)
        await session.refresh(approval)
        assert result["changed"] == 1
        assert change.status is RequestStatus.APPROVED
        assert approval.status is ApprovalStatus.APPROVED
