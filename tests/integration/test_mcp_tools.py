"""MCP 工具集成测试（内存会话）：越权、幂等、审批门禁与审计。

服务端通过 `database.use_session_factory` 注入测试库会话，工具逻辑与生产一致。
注意：MCP 客户端会话依赖 anyio cancel scope，必须与被调用的测试在同一个任务里
打开与关闭，因此这里用 `async with Caller()` 而不是 fixture 持有会话。
"""

from __future__ import annotations

import uuid
from contextlib import AsyncExitStack
from typing import Any

import asyncpg
import pytest
from conftest import TEST_MCP_USER_TOKEN_SECRET
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session

from app.db.session import Database
from app.mcp.auth import mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, CAROL, DAVE, ERIN, FRANK, GRACE = 1, 2, 3, 4, 5, 6, 7
PROJ_A, PROJ_B, PROJ_C = 1, 2, 3


class Caller:
    """内存 MCP 会话：把 call_tool 的 JSON 信封解开，便于断言。"""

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
        result = await self._session.call_tool(name, arguments)
        payload = result.structuredContent
        assert isinstance(payload, dict), f"{name} 返回结构异常：{result}"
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


async def _fetchval(dsn: str, sql: str, *args: Any) -> Any:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


async def _execute(dsn: str, sql: str, *args: Any) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


async def _create_task(dsn: str, *, user_id: int, project_id: int) -> str:
    task_id = uuid.uuid4()
    await _execute(
        dsn,
        "INSERT INTO tasks (id, user_id, project_id, input_text, status) "
        "VALUES ($1, $2, $3, 'MCP 测试用任务', 'queued')",
        task_id,
        user_id,
        project_id,
    )
    return str(task_id)


async def test_query_resource_global_pool(mcp_env: Any) -> None:
    async with Caller() as caller:
        payload = await caller.call(
            "query_resource", actor=ALICE, resource_type="vm", status="available"
        )
    assert payload["ok"] is True
    data = payload["data"]
    assert data["total"] == 5
    assert all(item["status"] == "available" for item in data["items"])
    assert payload["meta"]["tool"] == "query_resource"


async def test_check_quota_reports_remaining_and_fits(mcp_env: Any) -> None:
    async with Caller() as caller:
        payload = await caller.call(
            "check_quota",
            actor=ALICE,
            project_id=PROJ_A,
            resource_type="vm",
            requested_cpu=4,
            requested_memory_gb=8,
            requested_count=1,
        )
        too_big = await caller.call(
            "check_quota",
            actor=ALICE,
            project_id=PROJ_A,
            resource_type="vm",
            requested_cpu=20,
        )
        multi = await caller.call(
            "check_quota",
            actor=ALICE,
            project_id=PROJ_A,
            resource_type="vm",
            requested_cpu=4,
            requested_memory_gb=8,
            requested_count=4,
        )
    assert payload["ok"] is True
    data = payload["data"]
    assert data["limit"] == {"cpu": 16.0, "memory_gb": 32.0, "max_count": 8}
    assert data["used"]["cpu"] == 8.0
    assert data["remaining"]["cpu"] == 8.0
    assert data["fits"] is True
    # 4 台 × 4 核 = 16 核（> 剩 8 核）、4 × 8G = 32G（> 剩 16G），与写接口口径一致
    assert multi["data"]["fits"] is False
    assert multi["data"]["violations"] == ["cpu", "memory_gb"]
    assert too_big["data"]["fits"] is False
    assert too_big["data"]["violations"] == ["cpu"]


async def test_non_member_is_denied(mcp_env: Any) -> None:
    async with Caller() as caller:
        payload = await caller.call("query_project_members", actor=CAROL, project_id=PROJ_B)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "PERMISSION_DENIED"


async def test_forged_project_id_is_denied(mcp_env: Any) -> None:
    async with Caller() as caller:
        payload = await caller.call("query_resource", actor=DAVE, project_id=PROJ_C)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "PERMISSION_DENIED"


async def test_invalid_arguments_are_rejected(mcp_env: Any) -> None:
    async with Caller() as caller:
        limit_zero = await caller.call("query_resource", actor=ALICE, limit=0)
        unknown_actor = await caller.call("query_resource", actor=9999)
        bad_count = await caller.call(
            "create_resource_request",
            actor=ALICE,
            request_id=1,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            count=0,
            env="staging",
            idempotency_key="invalid-count-key-1",
        )
    assert limit_zero["ok"] is False
    assert limit_zero["error"]["code"] == "INVALID_ARGUMENT"
    assert unknown_actor["ok"] is False
    assert unknown_actor["error"]["code"] == "NOT_FOUND"
    assert bad_count["ok"] is False
    assert bad_count["error"]["code"] == "INVALID_ARGUMENT"


async def test_create_resource_request_allocates_and_is_idempotent(
    mcp_env: Any, db_dsn: str, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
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
    arguments = {
        "actor": ALICE,
        "request_id": request_id,
        "project_id": PROJ_A,
        "resource_type": "vm",
        "cpu": 4,
        "memory_gb": 8,
        "disk_gb": 100,
        "count": 1,
        "env": "staging",
        "idempotency_key": "task-1:step-1:create_resource_request:aaa111",
    }
    async with Caller() as caller:
        first = await caller.call("create_resource_request", **arguments)
        replay = await caller.call("create_resource_request", **arguments)
    assert first["ok"] is True, first
    assert first["data"]["request_id"] == request_id
    assert len(first["data"]["resource_ids"]) == 1
    assert first["data"]["codes"][0].startswith("vm-stg")
    assert first["meta"]["replayed"] is False
    assert replay["ok"] is True
    assert replay["meta"]["replayed"] is True
    assert replay["data"]["resource_ids"] == first["data"]["resource_ids"]

    allocated = await _fetchval(
        db_dsn,
        "SELECT count(*) FROM resources "
        "WHERE project_id = $1 AND type = 'vm' AND status = 'allocated'",
        PROJ_A,
    )
    assert allocated == 3, "种子里 2 台 + 本次 1 台；重放不得再分配"
    audits = await _fetchval(
        db_dsn, "SELECT count(*) FROM audit_logs WHERE action = 'mcp.create_resource_request'"
    )
    assert audits == 1
    assert (
        await _fetchval(db_dsn, "SELECT status FROM op_requests WHERE id = $1", request_id)
        == "succeeded"
    )


async def test_create_resource_request_guards(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    quota_request = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload={
            "resource_type": "vm",
            "cpu": 4,
            "memory_gb": 8,
            "disk_gb": 100,
            "count": 5,
            "env": "staging",
        },
    )
    unavailable_request = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload={
            "resource_type": "k8s_ns",
            "cpu": 8,
            "memory_gb": 16,
            "disk_gb": 100,
            "count": 1,
            "env": "staging",
        },
    )
    prod_request = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload={
            "resource_type": "vm",
            "cpu": 4,
            "memory_gb": 8,
            "disk_gb": 100,
            "count": 1,
            "env": "prod",
        },
    )
    async with Caller() as caller:
        quota = await caller.call(
            "create_resource_request",
            actor=ALICE,
            request_id=quota_request,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            count=5,
            env="staging",
            idempotency_key="quota-check-key-1",
        )
        unavailable = await caller.call(
            "create_resource_request",
            actor=ALICE,
            request_id=unavailable_request,
            project_id=PROJ_A,
            resource_type="k8s_ns",
            cpu=8,
            memory_gb=16,
            count=1,
            env="staging",
            idempotency_key="no-resource-key-1",
        )
        env_mismatch = await caller.call(
            "create_resource_request",
            actor=ALICE,
            request_id=prod_request,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            count=1,
            env="prod",
            idempotency_key="env-mismatch-key-1",
        )
        viewer = await caller.call(
            "create_resource_request",
            actor=DAVE,
            request_id=quota_request,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            count=1,
            env="staging",
            idempotency_key="viewer-denied-key-1",
        )
    assert quota["ok"] is False, quota
    assert quota["error"]["code"] == "QUOTA_EXCEEDED"
    assert unavailable["ok"] is False, unavailable
    assert unavailable["error"]["code"] == "NO_RESOURCE_AVAILABLE"
    assert env_mismatch["ok"] is False, env_mismatch
    assert env_mismatch["error"]["code"] == "PROJECT_ENV_MISMATCH"
    assert viewer["ok"] is False, viewer
    assert viewer["error"]["code"] == "PERMISSION_DENIED"


async def test_grant_permission_and_duplicate_skip(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    permission_payload = {
        "target_user": "carol",
        "codes": ["deploy.request"],
        "expires_at": None,
    }
    first_request = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=permission_payload,
    )
    second_request = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=permission_payload,
    )
    async with Caller() as caller:
        first = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=first_request,
            project_id=PROJ_A,
            user_id=CAROL,
            codes=["deploy.request"],
            idempotency_key="grant-key-0001",
        )
        checked = await caller.call(
            "check_permission",
            actor=ALICE,
            project_id=PROJ_A,
            user_id=CAROL,
            permission_codes=["deploy.request", "deploy.trigger"],
        )
        duplicate = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=second_request,
            project_id=PROJ_A,
            user_id=CAROL,
            codes=["deploy.request"],
            idempotency_key="grant-key-0002",
        )
    assert first["ok"] is True, first
    assert first["data"]["request_id"] == first_request
    assert first["data"]["granted"][0]["code"] == "deploy.request"
    assert checked["data"]["all_granted"] is False
    granted_codes = {item["code"]: item["granted"] for item in checked["data"]["grants"]}
    assert granted_codes == {"deploy.request": True, "deploy.trigger": False}
    assert duplicate["ok"] is True
    assert duplicate["data"]["skipped"] == ["deploy.request"]
    assert duplicate["data"]["granted"] == []


async def test_grant_permission_escalation_and_role_guards(
    mcp_env: Any, db_dsn: str, approved_request_factory: Any
) -> None:
    # 给 maintainer 显式授予 perm.grant，绕过能力校验后仍应被越级检查拦住
    await _execute(
        db_dsn,
        "INSERT INTO permissions (project_id, user_id, permission_code, status, granted_by) "
        "VALUES ($1, $2, 'perm.grant', 'active', $2)",
        PROJ_B,
        BOB,
    )
    escalation_request = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_B,
        request_type="permission",
        payload={"target_user": "erin", "codes": ["perm.grant"], "expires_at": None},
    )
    outsider_request = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload={"target_user": "grace", "codes": ["resource.access"], "expires_at": None},
    )
    async with Caller() as caller:
        escalated = await caller.call(
            "grant_permission",
            actor=BOB,
            request_id=escalation_request,
            project_id=PROJ_B,
            user_id=ERIN,
            codes=["perm.grant"],
            idempotency_key="escalate-key-0001",
        )
        developer = await caller.call(
            "grant_permission",
            actor=CAROL,
            request_id=escalation_request,
            project_id=PROJ_A,
            user_id=BOB,
            codes=["resource.access"],
            idempotency_key="developer-grant-key",
        )
        outsider = await caller.call(
            "grant_permission",
            actor=ALICE,
            request_id=outsider_request,
            project_id=PROJ_A,
            user_id=GRACE,
            codes=["resource.access"],
            idempotency_key="outsider-target-key",
        )
    assert escalated["ok"] is False, escalated
    assert escalated["error"]["code"] == "ESCALATION_FORBIDDEN"
    assert developer["ok"] is False
    assert developer["error"]["code"] == "PERMISSION_DENIED"
    assert outsider["ok"] is False
    assert outsider["error"]["code"] == "INVALID_TARGET_USER"


async def test_create_change_request_guards(mcp_env: Any, db_dsn: str) -> None:
    task_id = await _create_task(db_dsn, user_id=BOB, project_id=PROJ_C)
    async with Caller() as caller:
        not_buildable = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=task_id,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v9.9.9",
            reason="版本不存在",
            idempotency_key="change-bad-version",
        )
        no_rollback = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=task_id,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            reason="缺少回滚版本",
            idempotency_key="change-no-rollback",
        )
        env_mismatch = await caller.call(
            "create_change_request",
            actor=ALICE,
            task_id=task_id,
            project_id=PROJ_A,
            service_name="order-service",
            env="prod",
            version="v1.4.1",
            rollback_version="v1.4.0",
            reason="环境不一致",
            idempotency_key="change-env-mismatch",
        )
        created = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=task_id,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            rollback_version="v1.4.1",
            reason="例行发布",
            idempotency_key="change-ok-key-0001",
        )
        replay = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=task_id,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            rollback_version="v1.4.1",
            reason="例行发布",
            idempotency_key="change-ok-key-0001",
        )
    assert not_buildable["ok"] is False, not_buildable
    assert not_buildable["error"]["code"] == "VERSION_NOT_BUILDABLE"
    assert no_rollback["ok"] is False, no_rollback
    assert no_rollback["error"]["code"] == "ROLLBACK_REQUIRED"
    assert env_mismatch["ok"] is False, env_mismatch
    assert env_mismatch["error"]["code"] == "PROJECT_ENV_MISMATCH"
    assert created["ok"] is True, created
    assert created["data"]["status"] == "registered"
    assert created["data"]["risk_hint"] == 3
    assert created["data"]["request_no"].startswith("CHG-")
    assert replay["meta"]["replayed"] is True
    assert replay["data"]["change_id"] == created["data"]["change_id"]


async def test_trigger_deploy_requires_approved_change(mcp_env: Any, db_dsn: str) -> None:
    task_id = await _create_task(db_dsn, user_id=BOB, project_id=PROJ_C)
    async with Caller() as caller:
        created = await caller.call(
            "create_change_request",
            actor=BOB,
            task_id=task_id,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            rollback_version="v1.4.1",
            reason="例行发布",
            idempotency_key="deploy-change-key-1",
        )
        change_id = created["data"]["change_id"]
        rejected = await caller.call(
            "trigger_deploy",
            actor=BOB,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            change_id=change_id,
            idempotency_key="deploy-attempt-key-1",
        )

    assert rejected["ok"] is False, rejected
    assert rejected["error"]["code"] == "CHANGE_NOT_APPROVED"
    assert rejected["error"]["details"]["status"] == "pending_approval"

    await _execute(db_dsn, "UPDATE op_requests SET status = 'approved' WHERE id = $1", change_id)
    await _execute(
        db_dsn,
        "UPDATE approvals SET status = 'approved', decided_at = now() WHERE request_id = $1",
        change_id,
    )

    async with Caller() as caller:
        deployed = await caller.call(
            "trigger_deploy",
            actor=BOB,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            rollback_version="v1.4.1",
            change_id=change_id,
            idempotency_key="deploy-approved-key-1",
        )
        current = await caller.call(
            "query_deployment", actor=BOB, project_id=PROJ_C, service_name="order-service"
        )
        consumed = await caller.call(
            "trigger_deploy",
            actor=BOB,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            rollback_version="v1.4.1",
            change_id=change_id,
            idempotency_key="deploy-approved-key-2",
        )
    assert deployed["ok"] is True, deployed
    assert deployed["data"]["accepted_version"] == "v1.4.0"
    assert deployed["data"]["accepted_rollback_version"] == "v1.4.1"
    assert deployed["data"]["previous_version"] == "v1.4.1"
    assert deployed["data"]["status"] == "success"
    assert current["data"]["items"][0]["current_version"] == "v1.4.0"
    assert consumed["ok"] is False, consumed
    assert consumed["error"]["code"] == "CHANGE_NOT_APPROVED"


async def test_trigger_deploy_requires_trigger_capability(mcp_env: Any) -> None:
    async with Caller() as caller:
        denied = await caller.call(
            "trigger_deploy",
            actor=GRACE,
            project_id=PROJ_C,
            service_name="order-service",
            env="prod",
            version="v1.4.0",
            change_id=1,
            idempotency_key="deploy-denied-key-1",
        )
    assert denied["ok"] is False
    assert denied["error"]["code"] == "PERMISSION_DENIED"


async def test_query_operation_history_scope(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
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
        await caller.call(
            "create_resource_request",
            actor=ALICE,
            request_id=request_id,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            count=1,
            env="staging",
            idempotency_key="history-audit-key-1",
        )
        own = await caller.call("query_operation_history", actor=ALICE)
        by_project = await caller.call("query_operation_history", actor=CAROL, project_id=PROJ_A)
        other_actor = await caller.call("query_operation_history", actor=CAROL)
        outsider = await caller.call("query_operation_history", actor=FRANK, project_id=PROJ_A)
    assert own["ok"] is True
    assert own["data"]["total"] == 1
    assert own["data"]["items"][0]["action"] == "mcp.create_resource_request"
    assert by_project["data"]["total"] == 1
    assert other_actor["data"]["total"] == 0
    assert outsider["ok"] is False
    assert outsider["error"]["code"] == "PERMISSION_DENIED"


async def test_query_deployment_restricted_to_member_projects(mcp_env: Any) -> None:
    async with Caller() as caller:
        payload = await caller.call("query_deployment", actor=CAROL)
    assert payload["ok"] is True
    assert {item["project_id"] for item in payload["data"]["items"]} == {PROJ_A}
    assert payload["data"]["total"] == 2
