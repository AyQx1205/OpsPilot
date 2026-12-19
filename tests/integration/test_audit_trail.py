"""MCP 审计回归：task_id/target_id 正确、拒绝尝试落库（#33）。"""

from __future__ import annotations

import uuid
from contextlib import AsyncExitStack
from typing import Any

import pytest
from conftest import TEST_MCP_USER_TOKEN_SECRET
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy import select

from app.core import clock
from app.db.models.audit import AuditLog
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Approval, Task
from app.db.session import Database
from app.mcp.auth import mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, DAVE = 1, 2, 4
PROJ_A, PROJ_B, PROJ_C = 1, 2, 3


class Caller:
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
                actor, tool=name, secret=TEST_MCP_USER_TOKEN_SECRET
            )
        assert self._session is not None
        payload = (await self._session.call_tool(name, arguments)).structuredContent
        assert isinstance(payload, dict), f"{name} 返回结构异常"
        return payload


@pytest.fixture
async def database(settings: Any, clean_db: None) -> Any:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(db.session_factory)
    try:
        yield db
    finally:
        mcp_database.clear_session_factory()
        await db.dispose()


async def _create_task(database: Database, project_id: int = PROJ_A) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=project_id,
                input_text="审计回归",
                status=TaskStatus.WAITING_APPROVAL,
                pending={"type": "approval"},
                action="idle",
            )
        )
    return task_id


async def test_change_and_deploy_audits_carry_task_id(database: Database) -> None:
    task_id = await _create_task(database, project_id=PROJ_B)
    async with Caller() as caller:
        created = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=str(task_id),
            project_id=PROJ_B,
            service_name="order-service",
            env="staging",
            version="v1.4.2",
            reason="审计回归",
            idempotency_key="audit-change-key-1",
        )
    assert created["ok"] is True, created
    change_id = created["data"]["change_id"]

    async with database.session() as session:
        audit = await session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "mcp.create_change_request")
            .order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert audit.task_id == task_id
        assert audit.target_type == "change_request"
        assert audit.target_id == str(change_id)

        approval = await session.scalar(
            select(Approval).where(Approval.request_id == change_id)
        )
        assert approval is not None
        await wf.record_approval_decision(
            session,
            approval_id=approval.id,
            approver_id=ALICE,
            decision="approved",
            comment="同意",
            now=clock.now(),
        )

    async with Caller() as caller:
        deployed = await caller.call(
            "trigger_deploy",
            actor=BOB,
            project_id=PROJ_B,
            service_name="order-service",
            env="staging",
            version="v1.4.2",
            change_id=change_id,
            idempotency_key="audit-deploy-key-1",
        )
    assert deployed["ok"] is True, deployed

    async with database.session() as session:
        audit = await session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "mcp.trigger_deploy")
            .order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert audit.task_id == task_id


async def test_rejected_attempt_is_audited(database: Database) -> None:
    async with Caller() as caller:
        payload = await caller.call("query_resource", actor=DAVE, project_id=PROJ_C)
    assert payload["ok"] is False, payload
    assert payload["error"]["code"] == "PERMISSION_DENIED"

    async with database.session() as session:
        audit = await session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "mcp.query_resource.rejected")
            .order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert audit.actor_id == DAVE
        assert audit.detail["error"]["code"] == "PERMISSION_DENIED"


async def test_resource_audit_target_uses_ids(
    database: Database, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        database,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload={
            "resource_type": "vm",
            "cpu": 4,
            "memory_gb": 8,
            "disk_gb": 100,
            "count": 1,
            "env": "staging",
        },
    )
    async with Caller() as caller:
        created = await caller.call(
            "create_resource_request",
            actor=ALICE,
            request_id=request_id,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            disk_gb=100,
            count=1,
            env="staging",
            idempotency_key="audit-resource-key-1",
        )
    assert created["ok"] is True, created

    async with database.session() as session:
        audit = await session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "mcp.create_resource_request")
            .order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert audit.target_type == "resource"
        expected = ",".join(str(item) for item in created["data"]["resource_ids"])
        assert audit.target_id == expected
