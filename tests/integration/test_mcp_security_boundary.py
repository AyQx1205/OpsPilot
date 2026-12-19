"""MCP 写工具安全边界回归：审批、归属、参数一致性、身份绑定与重复执行。

所有用例都走真实 MCP 协议与真实数据库，服务端通过 `database.use_session_factory`
注入测试库会话；申请单状态由 fixture 直接构造，确保验证的是 MCP 侧独立防线，
而不是工作流的前置检查。
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from typing import Any

import pytest
from conftest import TEST_MCP_USER_TOKEN_SECRET
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy import func, select

from app.db.models.access import Deployment, Permission
from app.db.models.enums import (
    DeploymentStatus,
    ProjectEnv,
    ResourceStatus,
    ResourceType,
    TaskStatus,
)
from app.db.models.resources import Resource
from app.db.models.workflow import OpRequest, Task
from app.db.session import Database
from app.mcp.auth import mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, CAROL = 1, 2, 3
PROJ_A, PROJ_B = 1, 2

RESOURCE_PAYLOAD = {
    "resource_type": "vm",
    "cpu": 4,
    "memory_gb": 8,
    "disk_gb": 100,
    "count": 1,
    "env": "staging",
}
PERMISSION_PAYLOAD = {
    "target_user": "carol",
    "codes": ["deploy.request"],
    "expires_at": None,
}
DEPLOY_PAYLOAD = {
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
async def mcp_env(settings: Any, clean_db: None) -> Any:
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)
    try:
        yield database
    finally:
        mcp_database.clear_session_factory()
        await database.dispose()


def _resource_arguments(request_id: int, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "actor": BOB,
        "request_id": request_id,
        "project_id": PROJ_A,
        "resource_type": "vm",
        "cpu": 4,
        "memory_gb": 8,
        "disk_gb": 100,
        "count": 1,
        "env": "staging",
        "idempotency_key": f"sec-resource-{uuid.uuid4().hex[:8]}",
    }
    arguments.update(overrides)
    return arguments


async def _allocated_count(database: Database, project_id: int = PROJ_A) -> int:
    async with database.session() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(Resource)
                .where(
                    Resource.project_id == project_id,
                    Resource.type == ResourceType.VM,
                    Resource.status == ResourceStatus.ALLOCATED,
                )
            )
            or 0
        )


async def _permission_count(
    database: Database,
    user_id: int,
    *,
    project_id: int | None = None,
    code: str | None = None,
) -> int:
    stmt = (
        select(func.count())
        .select_from(Permission)
        .where(Permission.user_id == user_id)
    )
    if project_id is not None:
        stmt = stmt.where(Permission.project_id == project_id)
    if code is not None:
        stmt = stmt.where(Permission.permission_code == code)
    async with database.session() as session:
        return int(await session.scalar(stmt) or 0)


async def _deployment_version(database: Database) -> str:
    async with database.session() as session:
        deployment = await session.scalar(
            select(Deployment).where(
                Deployment.project_id == PROJ_B,
                Deployment.service_name == "order-service",
                Deployment.env == ProjectEnv.STAGING,
            )
        )
        assert deployment is not None
        return str(deployment.current_version)


async def test_resource_write_rejects_pending_request(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
        request_status="pending_approval",
        approval_status="pending",
    )
    async with Caller() as caller:
        result = await caller.call("create_resource_request", **_resource_arguments(request_id))

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_NOT_APPROVED"
    assert await _allocated_count(mcp_env) == 2


async def test_resource_write_requires_approved_approval_row(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    """申请单状态被改成 approved，但审批单仍 pending：MCP 必须独立拒绝。"""
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
        request_status="approved",
        approval_status="pending",
    )
    async with Caller() as caller:
        result = await caller.call("create_resource_request", **_resource_arguments(request_id))

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_NOT_APPROVED"
    assert result["error"]["details"]["approval_statuses"] == ["pending"]
    assert await _allocated_count(mcp_env) == 2


async def test_resource_write_rejects_payload_tampering(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
            "create_resource_request", **_resource_arguments(request_id, cpu=8)
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_PAYLOAD_MISMATCH"
    assert result["error"]["details"]["mismatched"]["cpu"] == {
        "approved": 4,
        "requested": 8.0,
    }
    assert await _allocated_count(mcp_env) == 2


async def test_resource_write_rejects_other_users_request(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    """换 actor 复用他人已审批申请：申请人绑定必须拒绝。"""
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
            "create_resource_request", **_resource_arguments(request_id, actor=BOB)
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PERMISSION_DENIED"
    assert await _allocated_count(mcp_env) == 2


async def test_resource_write_rejects_cross_project_request(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_B,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call("create_resource_request", **_resource_arguments(request_id))

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PERMISSION_DENIED"
    assert await _allocated_count(mcp_env, PROJ_A) == 2


async def test_executed_request_cannot_run_again_with_new_key(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        first = await caller.call("create_resource_request", **_resource_arguments(request_id))
        second = await caller.call("create_resource_request", **_resource_arguments(request_id))

    assert first["ok"] is True, first
    assert second["ok"] is False, second
    assert second["error"]["code"] == "REQUEST_NOT_APPROVED"
    assert await _allocated_count(mcp_env) == 3


async def test_concurrent_execution_of_same_request_only_once(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )

    async def run(key: str) -> dict[str, Any]:
        async with Caller() as caller:
            return await caller.call(
                "create_resource_request", **_resource_arguments(request_id, idempotency_key=key)
            )

    first, second = await asyncio.gather(run("concurrent-key-0001"), run("concurrent-key-0002"))
    results = [first, second]
    assert sum(1 for item in results if item["ok"]) == 1, results
    rejected = next(item for item in results if not item["ok"])
    assert rejected["error"]["code"] == "REQUEST_NOT_APPROVED"
    assert await _allocated_count(mcp_env) == 3


async def test_permission_write_requires_approval(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=PERMISSION_PAYLOAD,
        request_status="pending_approval",
        approval_status="pending",
    )
    async with Caller() as caller:
        result = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=request_id,
            project_id=PROJ_A,
            user_id=CAROL,
            codes=["deploy.request"],
            idempotency_key="sec-perm-pending-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_NOT_APPROVED"
    assert await _permission_count(
        mcp_env, CAROL, project_id=PROJ_A, code="deploy.request"
    ) == 0


async def test_permission_write_rejects_approval_row_mismatch(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=PERMISSION_PAYLOAD,
        request_status="approved",
        approval_status="rejected",
    )
    async with Caller() as caller:
        result = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=request_id,
            project_id=PROJ_A,
            user_id=CAROL,
            codes=["deploy.request"],
            idempotency_key="sec-perm-rejected-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_NOT_APPROVED"
    assert result["error"]["details"]["approval_statuses"] == ["rejected"]
    assert await _permission_count(
        mcp_env, CAROL, project_id=PROJ_A, code="deploy.request"
    ) == 0


async def test_permission_write_rejects_code_tampering(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=PERMISSION_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=request_id,
            project_id=PROJ_A,
            user_id=CAROL,
            codes=["deploy.trigger"],
            idempotency_key="sec-perm-codes-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_PAYLOAD_MISMATCH"
    assert await _permission_count(
        mcp_env, CAROL, project_id=PROJ_A, code="deploy.request"
    ) == 0
    assert await _permission_count(
        mcp_env, CAROL, project_id=PROJ_A, code="deploy.trigger"
    ) == 0


async def test_permission_write_rejects_target_tampering(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=PERMISSION_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=request_id,
            project_id=PROJ_A,
            user_id=BOB,
            codes=["deploy.request"],
            idempotency_key="sec-perm-target-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "REQUEST_PAYLOAD_MISMATCH"
    assert await _permission_count(
        mcp_env, BOB, project_id=PROJ_A, code="deploy.request"
    ) == 0


async def test_permission_write_rejects_other_users_request(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=PERMISSION_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
            "grant_permission",
            actor=BOB,
            request_id=request_id,
            project_id=PROJ_A,
            user_id=CAROL,
            codes=["deploy.request"],
            idempotency_key="sec-perm-owner-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PERMISSION_DENIED"
    assert await _permission_count(
        mcp_env, CAROL, project_id=PROJ_A, code="deploy.request"
    ) == 0


async def test_deploy_requires_approval_row_not_only_request_status(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_B,
        request_type="deploy",
        payload=DEPLOY_PAYLOAD,
        request_status="approved",
        approval_status="pending",
    )
    async with Caller() as caller:
        result = await caller.call(
            "trigger_deploy",
            actor=BOB,
            project_id=PROJ_B,
            service_name="order-service",
            env="staging",
            version="v1.4.2",
            change_id=request_id,
            idempotency_key="sec-deploy-approval-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "CHANGE_NOT_APPROVED"
    assert result["error"]["details"]["approval_statuses"] == ["pending"]
    assert await _deployment_version(mcp_env) == "v1.3.9"


async def test_deploy_rejects_other_users_change(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_B,
        request_type="deploy",
        payload=DEPLOY_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
            "trigger_deploy",
            actor=ALICE,
            project_id=PROJ_B,
            service_name="order-service",
            env="staging",
            version="v1.4.2",
            change_id=request_id,
            idempotency_key="sec-deploy-owner-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PERMISSION_DENIED"
    assert await _deployment_version(mcp_env) == "v1.3.9"


async def test_create_change_request_rejects_task_project_mismatch(
    mcp_env: Any,
) -> None:
    task_id = uuid.uuid4()
    async with mcp_env.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                input_text="跨项目变更单回归",
                status=TaskStatus.QUEUED,
            )
        )
    async with Caller() as caller:
        result = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=str(task_id),
            project_id=PROJ_B,
            service_name="order-service",
            env="staging",
            version="v1.4.2",
            reason="跨项目回归",
            idempotency_key="sec-change-project-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PERMISSION_DENIED"
    async with mcp_env.session() as session:
        count = await session.scalar(
            select(func.count()).select_from(OpRequest).where(OpRequest.task_id == task_id)
        )
    assert count == 0


async def test_deployment_status_is_untouched_when_write_rejected(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    """拒绝路径不得留下任何部署副作用（对 deploy 校验的补充断言）。"""
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_B,
        request_type="deploy",
        payload=DEPLOY_PAYLOAD,
        request_status="pending_approval",
        approval_status="pending",
    )
    async with Caller() as caller:
        result = await caller.call(
            "trigger_deploy",
            actor=BOB,
            project_id=PROJ_B,
            service_name="order-service",
            env="staging",
            version="v1.4.2",
            change_id=request_id,
            idempotency_key="sec-deploy-pending-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "CHANGE_NOT_APPROVED"
    assert await _deployment_version(mcp_env) == "v1.3.9"
    async with mcp_env.session() as session:
        deployment = await session.scalar(
            select(Deployment).where(
                Deployment.project_id == PROJ_B,
                Deployment.service_name == "order-service",
                Deployment.env == ProjectEnv.STAGING,
            )
        )
        assert deployment is not None
        assert deployment.status == DeploymentStatus.SUCCESS
        assert deployment.last_change_request_id is None
