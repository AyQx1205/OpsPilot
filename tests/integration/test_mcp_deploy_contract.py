"""trigger_deploy 契约回归：审批内容与执行入参必须一致，且不得重复部署。

对应自检清单 #2。直接构造"已审批"的变更单，绕开审批链路单独验证执行侧。
"""

from __future__ import annotations

import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import TEST_MCP_USER_TOKEN_SECRET
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy import delete, func, select

from app.db.models.access import Deployment
from app.db.models.audit import AuditLog
from app.db.models.enums import (
    ApprovalStatus,
    DeploymentStatus,
    ProjectEnv,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.session import Database
from app.mcp.auth import mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2
PROJ_A, PROJ_B = 1, 2
APPROVED_PAYLOAD = {
    "service_name": "order-service",
    "env": "staging",
    "version": "v1.4.2",
    "rollback_version": None,
}


class Caller:
    """内存 MCP 会话：保留 JSON 信封以便断言错误码。"""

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
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)
    try:
        yield database
    finally:
        mcp_database.clear_session_factory()
        await database.dispose()


async def _create_approved_change(database: Database) -> int:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_B,
                input_text="部署契约测试",
                status=TaskStatus.WAITING_APPROVAL,
            )
        )
        await session.flush()
        change = OpRequest(
            request_no=f"CHG-CONTRACT-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            type=RequestType.DEPLOY,
            project_id=PROJ_B,
            applicant_id=BOB,
            payload=dict(APPROVED_PAYLOAD),
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.APPROVED,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add(change)
        await session.flush()
        session.add(
            Approval(
                request_id=change.id,
                task_id=task_id,
                status=ApprovalStatus.APPROVED,
                required_role=UserRole.MAINTAINER,
                expires_at=datetime.now(UTC) + timedelta(hours=24),
                approver_id=ALICE,
                decided_at=datetime.now(UTC),
            )
        )
        await session.flush()
        change_id = int(change.id)
    return change_id


async def _deployment_snapshot(database: Database) -> tuple[str, DeploymentStatus, int | None]:
    async with database.session() as session:
        deployment = await session.scalar(
            select(Deployment).where(
                Deployment.project_id == PROJ_B,
                Deployment.service_name == "order-service",
                Deployment.env == ProjectEnv.STAGING,
            )
        )
        assert deployment is not None
        return (
            str(deployment.current_version),
            deployment.status,
            deployment.last_change_request_id,
        )


async def _change_status(database: Database, change_id: int) -> RequestStatus:
    async with database.session() as session:
        change = await session.get(OpRequest, change_id)
        assert change is not None
        return change.status


def _arguments(change_id: int, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "actor": BOB,
        "project_id": PROJ_B,
        "service_name": "order-service",
        "env": "staging",
        "version": "v1.4.2",
        "change_id": change_id,
        "idempotency_key": f"deploy-contract-{uuid.uuid4().hex[:8]}",
    }
    arguments.update(overrides)
    return arguments


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": "v1.4.0"},
        {"service_name": "user-service"},
        {"env": "prod"},
    ],
    ids=["version", "service", "env"],
)
async def test_payload_mismatch_blocks_deploy(
    database: Database, overrides: dict[str, str]
) -> None:
    change_id = await _create_approved_change(database)
    arguments = _arguments(change_id)
    arguments.update(overrides)

    async with Caller() as caller:
        result = await caller.call("trigger_deploy", **arguments)

    assert result["ok"] is False, result
    assert result["error"]["code"] == "CHANGE_PAYLOAD_MISMATCH"
    assert result["data"] is None

    current_version, status, last_change = await _deployment_snapshot(database)
    assert current_version == "v1.3.9"
    assert status == DeploymentStatus.SUCCESS
    assert last_change is None
    assert await _change_status(database, change_id) == RequestStatus.APPROVED

    async with database.session() as session:
        audits = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "mcp.trigger_deploy")
        )
    assert audits == 0


async def test_change_number_keeps_increasing_after_delete(database: Database) -> None:
    """删除较早变更单后，新单号必须继续递增（与 #29 同口径）。"""
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                input_text="CHG 单号回归",
                status=TaskStatus.QUEUED,
            )
        )

    def arguments(key: str, version: str) -> dict[str, Any]:
        return {
            "actor": BOB,
            "task_id": str(task_id),
            "project_id": PROJ_A,
            "service_name": "order-service",
            "env": "staging",
            "version": version,
            "reason": "单号回归",
            "idempotency_key": key,
        }

    async with Caller() as caller:
        first = await caller.call(
            "create_change_request", **arguments("chg-seq-0001", "v1.3.9")
        )
        second = await caller.call(
            "create_change_request", **arguments("chg-seq-0002", "v1.4.0")
        )
    assert first["ok"] is True, first
    assert second["ok"] is True, second
    second_seq = int(second["data"]["request_no"][-4:])

    async with database.session() as session:
        await session.execute(
            delete(OpRequest).where(OpRequest.id == first["data"]["change_id"])
        )

    async with Caller() as caller:
        third = await caller.call(
            "create_change_request", **arguments("chg-seq-0003", "v1.4.1")
        )
    assert third["ok"] is True, third
    assert int(third["data"]["request_no"][-4:]) == second_seq + 1


async def test_matching_payload_deploys_once(database: Database) -> None:
    change_id = await _create_approved_change(database)
    async with Caller() as caller:
        first = await caller.call("trigger_deploy", **_arguments(change_id))
        again = await caller.call(
            "trigger_deploy",
            **_arguments(change_id, idempotency_key="deploy-contract-second-key"),
        )

    assert first["ok"] is True, first
    assert first["data"]["accepted_version"] == "v1.4.2"
    assert again["ok"] is False, again
    assert again["error"]["code"] == "CHANGE_NOT_APPROVED"

    current_version, status, last_change = await _deployment_snapshot(database)
    assert current_version == "v1.4.2"
    assert status == DeploymentStatus.SUCCESS
    assert last_change == change_id
    assert await _change_status(database, change_id) == RequestStatus.SUCCEEDED
