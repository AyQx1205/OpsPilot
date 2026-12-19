"""OPS-006：审批 payload → Agent 执行计划 → MCP 校验 → 台账 → 回读的完整绑定。

全部使用真实 PostgreSQL、真实 MCP guard/工具与 SQLAlchemy 事务；
除计数包装器外不 Mock payload 比较、授权或执行台账。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update

from app.agent.nodes.execution import derive_status, make_execute, make_verify
from app.core import clock
from app.db.models.audit import AuditLog
from app.db.models.enums import (
    ActorType,
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
)
from app.db.models.projects import ProjectMember
from app.db.models.resources import Resource
from app.db.models.workflow import Approval, Execution, OpRequest, Task
from app.db.session import Database
from app.mcp.client.manager import MCPError
from app.mcp.server import database as mcp_database
from app.services.seed_service import seed_all
from app.services.task_service import apply_graph_result

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2
CAROL = 3
PROJ_A, PROJ_B, PROJ_C = 1, 2, 3

WRITE_TOOLS = {"create_resource_request", "grant_permission", "trigger_deploy"}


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


class CountingCaller:
    """真实 MCP 会话的计数包装：只统计写工具调用次数。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[str] = []
        self.writes: list[str] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        if name in WRITE_TOOLS:
            self.writes.append(name)
        return await self._inner.call_tool(name, arguments)

    async def close(self) -> None:
        return None


def resource_payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "resource_type": "vm",
        "cpu": 4,
        "memory_gb": 8,
        "disk_gb": 100,
        "count": 1,
        "env": "staging",
        "zone": None,
    }
    payload.update(overrides)
    return payload


def _state(
    task_id: uuid.UUID,
    request_id: int,
    *,
    drafts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "task_id": str(task_id),
        "user_id": BOB,
        "project_id": PROJ_A,
        "request_ids": [request_id],
        "drafts": drafts
        or [{"type": "resource", "payload": {"cpu": 1, "memory_gb": 1}}],
        "slots": {},
        "knowledge": [],
    }


async def _allocated_codes(env: Database, project_id: int) -> set[str]:
    async with env.session() as session:
        rows = await session.scalars(
            select(Resource).where(
                Resource.project_id == project_id,
                Resource.type == "vm",
                Resource.status == "allocated",
            )
        )
        return {row.code for row in rows}


# ------------------------------ B. MCP 完整 payload 比较 ------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"resource_type": "db"},
        {"cpu": 2},
        {"memory_gb": 4},
        {"disk_gb": 50},
        {"count": 2},
        {"env": "prod"},
        {"zone": "stg-2"},
    ],
)
async def test_resource_each_field_tamper_is_rejected(
    env: Database,
    settings: Any,
    mcp_caller: Any,
    approved_request_factory: Any,
    overrides: dict[str, Any],
) -> None:
    payload = resource_payload()
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource", payload=payload
    )
    async with env.session() as session:
        before = await session.scalar(
            select(text("count(*)")).select_from(text("resources")).where(
                text("project_id = 1 and type = 'vm' and status = 'allocated'")
            )
        )

    args = {
        **payload,
        **overrides,
        "actor": BOB,
        "request_id": request_id,
        "project_id": PROJ_A,
        "idempotency_key": "resource-tamper-key-1",
    }
    async with mcp_caller() as caller:
        with pytest.raises(MCPError) as excinfo:
            await caller.call_tool("create_resource_request", args)
    assert excinfo.value.code == "REQUEST_PAYLOAD_MISMATCH"

    async with env.session() as session:
        after = await session.scalar(
            select(text("count(*)")).select_from(text("resources")).where(
                text("project_id = 1 and type = 'vm' and status = 'allocated'")
            )
        )
    assert int(after) == int(before)


async def test_resource_zone_exact_match_and_no_fallback(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    zone_payload = resource_payload(cpu=2, memory_gb=4, disk_gb=50, zone="stg-1")
    # stg-1 没有可用资源（seed 中 vm-stg-0008 为 maintenance），不得退回 stg-2
    request_stg1 = await approved_request_factory(
        env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=zone_payload,
    )
    async with mcp_caller() as caller:
        with pytest.raises(MCPError) as excinfo:
            await caller.call_tool(
                "create_resource_request",
                {
                    **zone_payload,
                    "actor": BOB,
                    "request_id": request_stg1,
                    "project_id": PROJ_A,
                    "idempotency_key": "zone-none-available-key",
                },
            )
    assert excinfo.value.code == "NO_RESOURCE_AVAILABLE"
    assert "vm-stg-0008" not in await _allocated_codes(env, PROJ_A)

    # 放出一台 stg-1 后，只应分配 stg-1 的这台
    async with env.session() as session:
        await session.execute(
            update(Resource)
            .where(Resource.code == "vm-stg-0008")
            .values(status="available", project_id=None)
        )
    request_stg1_ok = await approved_request_factory(
        env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=zone_payload,
    )
    async with mcp_caller() as caller:
        result = await caller.call_tool(
            "create_resource_request",
            {
                **zone_payload,
                "actor": BOB,
                "request_id": request_stg1_ok,
                "project_id": PROJ_A,
                "idempotency_key": "zone-exact-key",
            },
        )
    assert result["codes"] == ["vm-stg-0008"]

    # 审批 zone=stg-1 却传 stg-2：必须在选资源前拒绝
    request_mismatch = await approved_request_factory(
        env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=zone_payload,
    )
    async with mcp_caller() as caller:
        with pytest.raises(MCPError) as excinfo:
            await caller.call_tool(
                "create_resource_request",
                {
                    **{**zone_payload, "zone": "stg-2"},
                    "actor": BOB,
                    "request_id": request_mismatch,
                    "project_id": PROJ_A,
                    "idempotency_key": "zone-mismatch-key",
                },
            )
    assert excinfo.value.code == "REQUEST_PAYLOAD_MISMATCH"


async def test_resource_zone_none_keeps_env_prefix_behavior(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload=resource_payload(zone=None),
    )
    async with mcp_caller() as caller:
        result = await caller.call_tool(
            "create_resource_request",
            {
                **resource_payload(zone=None),
                "actor": ALICE,
                "request_id": request_id,
                "project_id": PROJ_A,
                "idempotency_key": "zone-default-key",
            },
        )
    assert result["codes"]
    async with env.session() as session:
        resource = await session.scalar(select(Resource).where(Resource.code == result["codes"][0]))
    assert resource is not None
    assert (resource.spec or {}).get("zone", "").startswith("stg")


async def test_deploy_prod_rollback_binding(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    payload = {
        "service_name": "order-service",
        "env": "prod",
        "version": "v1.4.0",
        "rollback_version": "v1.4.1",
    }
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_C, request_type="deploy", payload=payload
    )
    base_args = {
        "actor": BOB,
        "project_id": PROJ_C,
        "service_name": "order-service",
        "env": "prod",
        "version": "v1.4.0",
        "change_id": request_id,
    }
    async with env.session() as session:
        before_version = await session.scalar(
            select(text("current_version")).select_from(text("deployments")).where(
                text("project_id = 3 and service_name = 'order-service'")
            )
        )

    async with mcp_caller() as caller:
        # 遗漏 rollback_version
        with pytest.raises(MCPError) as missing:
            await caller.call_tool(
                "trigger_deploy",
                {**base_args, "idempotency_key": "rollback-missing-key"},
            )
        assert missing.value.code == "CHANGE_PAYLOAD_MISMATCH"

        # 篡改 rollback_version
        with pytest.raises(MCPError) as tampered:
            await caller.call_tool(
                "trigger_deploy",
                {
                    **base_args,
                    "rollback_version": "v1.4.0",
                    "idempotency_key": "rollback-tampered-key",
                },
            )
        assert tampered.value.code == "CHANGE_PAYLOAD_MISMATCH"

    async with env.session() as session:
        after_version = await session.scalar(
            select(text("current_version")).select_from(text("deployments")).where(
                text("project_id = 3 and service_name = 'order-service'")
            )
        )
        request_status = await session.scalar(
            select(OpRequest.status).where(OpRequest.id == request_id)
        )
        approval_status = await session.scalar(
            select(Approval.status).where(Approval.request_id == request_id)
        )
        success_audits = await session.scalar(
            select(text("count(*)"))
            .select_from(text("audit_logs"))
            .where(text("action = 'mcp.trigger_deploy'"))
        )
    assert after_version == before_version
    assert RequestStatus(request_status) is RequestStatus.APPROVED
    assert ApprovalStatus(approval_status) is ApprovalStatus.APPROVED
    assert int(success_audits) == 0

    async with mcp_caller() as caller:
        result = await caller.call_tool(
            "trigger_deploy",
            {
                **base_args,
                "rollback_version": "v1.4.1",
                "idempotency_key": "rollback-correct-key",
            },
        )
    assert result["accepted_version"] == "v1.4.0"
    assert result["accepted_rollback_version"] == "v1.4.1"


async def test_permission_payload_full_comparison(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    payload = {"target_user": "carol", "codes": ["deploy.trigger"], "expires_at": None}
    request_ok = await approved_request_factory(
        env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload=payload,
        task_user_id=ALICE,
    )
    async with mcp_caller() as caller:
        granted = await caller.call_tool(
            "grant_permission",
            {
                "actor": ALICE,
                "request_id": request_ok,
                "project_id": PROJ_A,
                "user_id": CAROL,
                "codes": ["deploy.trigger"],
                "expires_at": None,
                "idempotency_key": "permission-ok-key",
            },
        )
    assert granted["user_id"] == CAROL

    tampered_cases = [
        {"codes": ["deploy.request"]},
        {
            "expires_at": (clock.now() + timedelta(days=1)).isoformat(),
        },
        {"user_id": BOB},
    ]
    for index, overrides in enumerate(tampered_cases):
        request_id = await approved_request_factory(
            env,
            actor_id=ALICE,
            project_id=PROJ_A,
            request_type="permission",
            payload=payload,
            task_user_id=ALICE,
        )
        args = {
            "actor": ALICE,
            "request_id": request_id,
            "project_id": PROJ_A,
            "user_id": CAROL,
            "codes": ["deploy.trigger"],
            "expires_at": None,
            "idempotency_key": f"permission-tamper-{index}",
        }
        args.update(overrides)
        async with mcp_caller() as caller:
            with pytest.raises(MCPError) as excinfo:
                await caller.call_tool("grant_permission", args)
        assert excinfo.value.code in {
            "REQUEST_PAYLOAD_MISMATCH",
            "INVALID_TARGET_USER",
        }


# ------------------------------ C. Agent 只用 DB payload ------------------------------


async def test_execute_uses_db_payload_not_state_drafts(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    approved_payload = resource_payload()
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource", payload=approved_payload
    )
    async with env.session() as session:
        task_id = await session.scalar(
            select(OpRequest.task_id).where(OpRequest.id == request_id)
        )
    assert task_id is not None

    state = _state(
        task_id,
        request_id,
        drafts=[
            {
                "type": "resource",
                "payload": resource_payload(cpu=1, memory_gb=1, zone="prd-1"),
            }
        ],
    )
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    assert "abort_reason" not in result or result.get("abort_reason") is None
    assert result["step_results"][0]["ok"] is True, result
    plan = result["execution_plan"][0]
    assert plan["args"]["cpu"] == approved_payload["cpu"]
    assert plan["args"]["memory_gb"] == approved_payload["memory_gb"]
    assert plan["args"]["zone"] == approved_payload["zone"]
    assert counting.writes == ["create_resource_request"]

    async with env.session() as session:
        resource = await session.scalar(
            select(Resource).where(Resource.code == result["step_results"][0]["data"]["codes"][0])
        )
    assert resource is not None
    assert resource.spec["cpu"] == approved_payload["cpu"]


async def test_execute_fails_closed_on_request_mapping_mismatch(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    async with env.session() as session:
        task_id = await session.scalar(
            select(OpRequest.task_id).where(OpRequest.id == request_id)
        )
        assert task_id is not None
        await session.execute(
            update(OpRequest).where(OpRequest.id == request_id).values(project_id=PROJ_B)
        )

    state = _state(task_id, request_id)
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    assert result["abort_reason"]["code"] == "REQUEST_PROJECT_MISMATCH"
    assert counting.calls == []


async def test_execute_fails_closed_when_request_ids_do_not_match_db(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    async with env.session() as session:
        task_id = await session.scalar(
            select(OpRequest.task_id).where(OpRequest.id == request_id)
        )
    assert task_id is not None
    state = _state(task_id, request_id)
    state["request_ids"] = [request_id, request_id + 999]

    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    assert result["abort_reason"]["code"] == "REQUEST_MAPPING_INVALID"
    assert counting.calls == []


async def test_mcp_rechecks_target_membership_after_member_removed(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload={"target_user": "carol", "codes": ["deploy.trigger"], "expires_at": None},
    )
    async with env.session() as session:
        task_id = await session.scalar(
            select(OpRequest.task_id).where(OpRequest.id == request_id)
        )
        await session.execute(
            delete(ProjectMember).where(
                ProjectMember.project_id == PROJ_A, ProjectMember.user_id == CAROL
            )
        )
    assert task_id is not None
    # MCP 侧独立复核：即使 Agent 已放行，目标用户被移出项目也必须拒绝
    async with mcp_caller() as caller:
        with pytest.raises(MCPError) as excinfo:
            await caller.call_tool(
                "grant_permission",
                {
                    "actor": ALICE,
                    "request_id": request_id,
                    "project_id": PROJ_A,
                    "user_id": CAROL,
                    "codes": ["deploy.trigger"],
                    "expires_at": None,
                    "idempotency_key": "permission-member-removed-key",
                },
            )
    assert excinfo.value.code == "INVALID_TARGET_USER"
    async with env.session() as session:
        granted = await session.scalar(
            select(text("count(*)"))
            .select_from(text("permissions"))
            .where(
                text("project_id = 1 and user_id = 3 and permission_code = 'deploy.trigger'")
            )
        )
    assert int(granted) == 0


async def test_execute_resolves_permission_target_from_database(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    """permission 的 user_id 来自数据库用户表，不依赖 checkpoint/tool_context。"""
    request_id = await approved_request_factory(
        env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="permission",
        payload={"target_user": "carol", "codes": ["deploy.trigger"], "expires_at": None},
        task_user_id=ALICE,
    )
    async with env.session() as session:
        task_id = await session.scalar(
            select(OpRequest.task_id).where(OpRequest.id == request_id)
        )
    assert task_id is not None
    state = {
        "task_id": str(task_id),
        "user_id": ALICE,
        "project_id": PROJ_A,
        "request_ids": [request_id],
        "drafts": [
            {
                "type": "permission",
                "payload": {"target_user": "bob", "codes": ["deploy.request"]},
            }
        ],
        "tool_context": {
            "checks": {
                "0:query_project_members": {
                    "items": [{"user_id": BOB, "username": "bob"}]
                }
            }
        },
        "slots": {},
        "knowledge": [],
    }
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    assert result["step_results"][0]["ok"] is True, result
    plan = result["execution_plan"][0]
    assert plan["args"]["user_id"] == CAROL
    assert plan["args"]["codes"] == ["deploy.trigger"]
    async with env.session() as session:
        granted = await session.scalar(
            select(text("count(*)"))
            .select_from(text("permissions"))
            .where(
                text(
                    "project_id = 1 and user_id = 3 "
                    "and permission_code = 'deploy.trigger' and status = 'active'"
                )
            )
        )
    assert int(granted) == 1


async def test_execute_fails_closed_on_invalid_db_payload(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    async with env.session() as session:
        task_id = await session.scalar(
            select(OpRequest.task_id).where(OpRequest.id == request_id)
        )
        await session.execute(
            update(OpRequest)
            .where(OpRequest.id == request_id)
            .values(payload={"cpu": -1, "memory_gb": 1})
        )
    assert task_id is not None
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(
            _state(task_id, request_id)
        )
    assert result["abort_reason"]["code"] == "REQUEST_PAYLOAD_INVALID"
    assert counting.calls == []


# ------------------------------ D. 旧 Execution key 兼容 ------------------------------


async def _prepare_succeeded_execution(
    env: Database, request_id: int, *, key: str
) -> tuple[uuid.UUID, str]:
    async with env.session() as session:
        request = await session.get(OpRequest, request_id)
        assert request is not None
        task = await session.get(Task, request.task_id)
        assert task is not None
        resource = await session.scalar(
            select(Resource)
            .where(Resource.status == "available", Resource.type == "vm")
            .order_by(Resource.id)
            .with_for_update()
        )
        assert resource is not None
        resource.status = "allocated"
        resource.project_id = task.project_id
        request.status = RequestStatus.SUCCEEDED
        request.executed_at = clock.now()
        session.add(
            Execution(
                task_id=task.id,
                request_id=request_id,
                step_no=1,
                tool_name="create_resource_request",
                idempotency_key=key,
                status=ExecutionStatus.SUCCEEDED,
                request_payload={"legacy": True},
                response_payload={
                    "request_id": request_id,
                    "codes": [resource.code],
                    "resource_ids": [resource.id],
                    "project_id": task.project_id,
                },
            )
        )
        await session.flush()
        return task.id, resource.code


async def test_recovery_replays_legacy_succeeded_execution_without_mcp_write(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    task_id, code = await _prepare_succeeded_execution(env, request_id, key="legacy-key-v1")
    state = _state(task_id, request_id)

    async with env.session() as session:
        before_keys = list(
            (await session.scalars(select(Execution.idempotency_key))).all()
        )

    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    step = result["step_results"][0]
    assert step["ok"] is True
    assert step["idempotency_key"] == "legacy-key-v1"
    assert step["data"]["replayed"] is True
    assert code in step["data"]["codes"]
    assert counting.writes == []

    async with env.session() as session:
        after_keys = list(
            (await session.scalars(select(Execution.idempotency_key))).all()
        )
    assert after_keys == before_keys


async def test_recovery_does_not_retry_legacy_unknown_execution(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    async with env.session() as session:
        request = await session.get(OpRequest, request_id)
        assert request is not None
        session.add(
            Execution(
                task_id=request.task_id,
                request_id=request_id,
                step_no=1,
                tool_name="create_resource_request",
                idempotency_key="legacy-unknown-key",
                status=ExecutionStatus.UNKNOWN,
                request_payload={"legacy": True},
            )
        )
        await session.flush()
        task_id = request.task_id
    state = _state(task_id, request_id)

    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    step = result["step_results"][0]
    assert step["ok"] is False
    assert step["error"]["code"] == "EXECUTION_UNKNOWN"
    assert counting.writes == []
    async with env.session() as session:
        count = await session.scalar(
            select(text("count(*)")).select_from(text("executions"))
        )
        key = await session.scalar(select(Execution.idempotency_key))
    assert int(count) == 1
    assert key == "legacy-unknown-key"


async def test_partial_success_replays_first_step_and_executes_remaining(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    first_request = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(cpu=2, memory_gb=2),
    )
    second_request = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(cpu=2, memory_gb=2),
    )
    async with env.session() as session:
        first = await session.get(OpRequest, first_request)
        assert first is not None
        task_id = first.task_id
        second = await session.get(OpRequest, second_request)
        assert second is not None
        # 两张申请单必须挂在同一任务下
        second.task_id = task_id
        await session.flush()

    await _prepare_succeeded_execution(env, first_request, key="legacy-step-1")

    state = _state(task_id, first_request)
    state["request_ids"] = [first_request, second_request]
    state["drafts"] = [
        {"type": "resource", "payload": resource_payload(cpu=2, memory_gb=2)},
        {"type": "resource", "payload": resource_payload(cpu=2, memory_gb=2)},
    ]

    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)
        assert [item["ok"] for item in result["step_results"]] == [True, True]
        assert result["step_results"][0]["data"]["replayed"] is True
        assert counting.writes == ["create_resource_request"]

        # 重复执行消息：两步都命中台账，不再产生写调用
        second_run = await make_execute(env.session_factory, settings, counting)(state)
    if second_run.get("step_results"):
        assert [item["ok"] for item in second_run["step_results"]] == [True, True], second_run
    else:
        # 策略的重复申请检查可能直接拒绝第二次执行；同样不得产生副作用
        assert second_run["abort_reason"]["code"] == "POLICY_DENIED", second_run
    assert counting.writes == ["create_resource_request"]
    async with env.session() as session:
        keys = list(
            (
                await session.scalars(
                    select(Execution.idempotency_key).order_by(Execution.step_no)
                )
            ).all()
        )
    assert keys[0] == "legacy-step-1"


# ------------------------------ E. 回读校验 ------------------------------


async def test_verify_detects_zone_mismatch(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    async with env.session() as session:
        await session.execute(
            update(Resource)
            .where(Resource.code == "vm-stg-0008")
            .values(status="available", project_id=None)
        )
    async with mcp_caller() as caller:
        # 把 stg-2 资源真实分配给项目，再以“批准 zone=stg-1”回读
        async with env.session() as session:
            resource = await session.scalar(
                select(Resource).where(Resource.code == "vm-stg-0004")
            )
            assert resource is not None
            resource.status = "allocated"
            resource.project_id = PROJ_A
            await session.flush()
        state = {
            "task_id": str(uuid.uuid4()),
            "user_id": BOB,
            "project_id": PROJ_A,
            "execution_plan": [
                {
                    "step_no": 1,
                    "tool": "create_resource_request",
                    "type": "resource",
                    "args": {"zone": "stg-1"},
                    "request_id": 1,
                }
            ],
            "step_results": [
                {
                    "step_no": 1,
                    "tool": "create_resource_request",
                    "ok": True,
                    "idempotency_key": "verify-zone-key",
                    "data": {"codes": ["vm-stg-0004"]},
                    "error": None,
                }
            ],
        }
        verified = await make_verify(caller)(state)
    assert verified["verified"] is False
    status, _ = derive_status({**state, "verified": False})
    assert status == "failed"


async def test_verify_detects_deploy_rollback_mismatch(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    state = {
        "task_id": str(uuid.uuid4()),
        "user_id": BOB,
        "project_id": PROJ_C,
        "execution_plan": [
            {
                "step_no": 1,
                "tool": "trigger_deploy",
                "type": "deploy",
                "args": {
                    "service_name": "order-service",
                    "env": "prod",
                    "rollback_version": "v1.4.1",
                },
                "request_id": 1,
            }
        ],
        "step_results": [
            {
                "step_no": 1,
                "tool": "trigger_deploy",
                "ok": True,
                "idempotency_key": "verify-deploy-key",
                "data": {
                    "accepted_version": "v1.4.0",
                    "accepted_rollback_version": "v1.4.0",
                },
                "error": None,
            }
        ],
    }
    async with mcp_caller() as caller:
        verified = await make_verify(caller)(state)
    assert verified["verified"] is False


async def test_verify_requires_plan_and_result_length_match(
    env: Database, settings: Any, mcp_caller: Any
) -> None:
    state = {
        "task_id": str(uuid.uuid4()),
        "user_id": BOB,
        "project_id": PROJ_A,
        "execution_plan": [
            {"step_no": 1, "type": "resource", "args": {}, "tool": "create_resource_request"},
            {"step_no": 2, "type": "resource", "args": {}, "tool": "create_resource_request"},
        ],
        "step_results": [
            {
                "step_no": 1,
                "tool": "create_resource_request",
                "ok": True,
                "idempotency_key": "verify-len-key",
                "data": {"codes": ["x"]},
                "error": None,
            }
        ],
    }
    async with mcp_caller() as caller:
        verified = await make_verify(caller)(state)
    assert verified["verified"] is False


# ------------------------------ 跨环境 zone ------------------------------


async def test_policy_rejects_cross_env_zone(env: Database, settings: Any) -> None:
    from app.services import workflow_service as wf

    cases = [
        (PROJ_A, BOB, "staging", "prd-1"),
        (PROJ_C, BOB, "prod", "stg-1"),
    ]
    for project_id, actor, env_name, zone in cases:
        async with env.session() as session:
            policy = await wf.evaluate_task(
                session,
                state={
                    "project_id": project_id,
                    "user_id": actor,
                    "drafts": [
                        {
                            "type": "resource",
                            "payload": {
                                "resource_type": "vm",
                                "cpu": 1,
                                "memory_gb": 1,
                                "env": env_name,
                                "zone": zone,
                            },
                        }
                    ],
                    "slots": {},
                    "tool_context": {},
                },
                settings=settings,
            )
        codes = {item["code"] for item in policy["violations"]}
        assert policy["decision"] == "deny"
        assert "ZONE_ENV_MISMATCH" in codes, policy


@pytest.mark.parametrize(
    ("project_id", "env_name", "zone"),
    [(PROJ_A, "staging", "prd-1"), (PROJ_C, "prod", "stg-1")],
)
async def test_mcp_rejects_cross_env_zone_without_side_effects(
    env: Database,
    settings: Any,
    mcp_caller: Any,
    approved_request_factory: Any,
    project_id: int,
    env_name: str,
    zone: str,
) -> None:
    payload = resource_payload(env=env_name, zone=zone, cpu=1, memory_gb=1)
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=project_id, request_type="resource", payload=payload
    )
    async with env.session() as session:
        before_allocated = await session.scalar(
            select(text("count(*)"))
            .select_from(text("resources"))
            .where(text("status = 'allocated'"))
        )
        before_audit = await session.scalar(
            select(text("count(*)"))
            .select_from(text("audit_logs"))
            .where(text("action = 'mcp.create_resource_request'"))
        )

    async with mcp_caller() as caller:
        with pytest.raises(MCPError) as excinfo:
            await caller.call_tool(
                "create_resource_request",
                {
                    **payload,
                    "actor": BOB,
                    "request_id": request_id,
                    "project_id": project_id,
                    "idempotency_key": "cross-env-zone-key",
                },
            )
    assert excinfo.value.code == "ZONE_ENV_MISMATCH"

    async with env.session() as session:
        after_allocated = await session.scalar(
            select(text("count(*)"))
            .select_from(text("resources"))
            .where(text("status = 'allocated'"))
        )
        after_audit = await session.scalar(
            select(text("count(*)"))
            .select_from(text("audit_logs"))
            .where(text("action = 'mcp.create_resource_request'"))
        )
        request_status = await session.scalar(
            select(OpRequest.status).where(OpRequest.id == request_id)
        )
    assert int(after_allocated) == int(before_allocated)
    assert int(after_audit) == int(before_audit)
    assert RequestStatus(request_status) is RequestStatus.APPROVED


# ------------------------------ 旧 RUNNING 台账恢复 ------------------------------


def _canonical_resource_args(request_id: int, *, key: str) -> dict[str, Any]:
    return {
        "actor": BOB,
        "request_id": request_id,
        "project_id": PROJ_A,
        "resource_type": "vm",
        "cpu": 4,
        "memory_gb": 8,
        "disk_gb": 100,
        "count": 1,
        "env": "staging",
        "zone": None,
        "idempotency_key": key,
    }


async def _prepare_legacy_running(
    env: Database,
    request_id: int,
    *,
    key: str,
    request_payload: dict[str, Any],
    with_audit: bool,
    request_succeeded: bool,
) -> tuple[uuid.UUID, int, str]:
    async with env.session() as session:
        request = await session.get(OpRequest, request_id)
        assert request is not None
        task = await session.get(Task, request.task_id)
        assert task is not None
        resource = await session.scalar(
            select(Resource)
            .where(Resource.status == "available", Resource.type == "vm")
            .order_by(Resource.id)
            .with_for_update()
        )
        assert resource is not None
        if request_succeeded:
            resource.status = "allocated"
            resource.project_id = task.project_id
            request.status = RequestStatus.SUCCEEDED
            request.executed_at = clock.now()
        session.add(
            Execution(
                task_id=task.id,
                request_id=request_id,
                step_no=1,
                tool_name="create_resource_request",
                idempotency_key=key,
                status=ExecutionStatus.RUNNING,
                request_payload=request_payload,
            )
        )
        if with_audit:
            session.add(
                AuditLog(
                    actor_type=ActorType.AGENT,
                    actor_id=BOB,
                    action="mcp.create_resource_request",
                    target_type="resource",
                    target_id=str(resource.id),
                    task_id=task.id,
                    detail={
                        "idempotency_key": key,
                        "project_id": task.project_id,
                        "result": {
                            "request_id": request_id,
                            "resource_ids": [resource.id],
                            "codes": [resource.code],
                            "project_id": task.project_id,
                        },
                    },
                )
            )
        await session.flush()
        return task.id, resource.id, resource.code


async def test_legacy_running_with_success_audit_is_reconciled_read_only(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    key = "legacy-running-key-1"
    task_id, resource_id, code = await _prepare_legacy_running(
        env,
        request_id,
        key=key,
        request_payload=_canonical_resource_args(request_id, key=key),
        with_audit=True,
        request_succeeded=True,
    )
    state = _state(task_id, request_id)
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    step = result["step_results"][0]
    assert step["ok"] is True
    assert step["data"]["replayed"] is True
    assert code in step["data"]["codes"]
    assert counting.writes == []
    async with env.session() as session:
        execution = await session.scalar(
            select(Execution).where(Execution.request_id == request_id)
        )
        request = await session.get(OpRequest, request_id)
        assert execution is not None
        assert execution.status is ExecutionStatus.SUCCEEDED
        assert execution.idempotency_key == key
        assert request is not None
        assert request.status is RequestStatus.SUCCEEDED
        status, error = derive_status(
            {**state, "execution_plan": result["execution_plan"], "step_results": result["step_results"]}
        )
        await apply_graph_result(
            session,
            task_id=task_id,
            result={"status": status, "errors": [error] if error else []},
        )
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status.value == "succeeded"


async def test_legacy_running_incompatible_payload_goes_to_manual_review(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    key = "legacy-running-key-2"
    task_id, _, _ = await _prepare_legacy_running(
        env,
        request_id,
        key=key,
        request_payload={"cpu": 4, "memory_gb": 8, "idempotency_key": key},
        with_audit=True,
        request_succeeded=True,
    )
    state = _state(task_id, request_id)
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    step = result["step_results"][0]
    assert step["ok"] is False
    assert step["error"]["code"] == "EXECUTION_UNKNOWN"
    assert counting.writes == []
    async with env.session() as session:
        execution = await session.scalar(
            select(Execution).where(Execution.request_id == request_id)
        )
        request = await session.get(OpRequest, request_id)
        assert execution is not None
        assert execution.status is ExecutionStatus.UNKNOWN
        assert execution.error_code == "EXECUTION_RECONCILIATION_REQUIRED"
        assert request is not None
        assert request.status is RequestStatus.SUCCEEDED
        status, error = derive_status(
            {**state, "execution_plan": result["execution_plan"], "step_results": result["step_results"]}
        )
        assert status == "failed"
        assert error is not None and error["code"] == "EXECUTION_UNKNOWN"
        await apply_graph_result(
            session,
            task_id=task_id,
            result={"status": status, "errors": [error]},
        )
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status.value == "failed"
        assert task.error_code == "EXECUTION_UNKNOWN"
        request = await session.get(OpRequest, request_id)
        assert request is not None and request.status is RequestStatus.SUCCEEDED


async def test_legacy_running_without_success_audit_is_not_retried(
    env: Database, settings: Any, mcp_caller: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        env, actor_id=BOB, project_id=PROJ_A, request_type="resource",
        payload=resource_payload(),
    )
    key = "legacy-running-key-3"
    task_id, _, _ = await _prepare_legacy_running(
        env,
        request_id,
        key=key,
        request_payload=_canonical_resource_args(request_id, key=key),
        with_audit=False,
        request_succeeded=False,
    )
    state = _state(task_id, request_id)
    async with mcp_caller() as inner:
        counting = CountingCaller(inner)
        result = await make_execute(env.session_factory, settings, counting)(state)

    step = result["step_results"][0]
    assert step["ok"] is False
    assert step["error"]["code"] == "EXECUTION_UNKNOWN"
    assert counting.writes == []
    async with env.session() as session:
        execution = await session.scalar(
            select(Execution).where(Execution.request_id == request_id)
        )
        request = await session.get(OpRequest, request_id)
        assert execution is not None
        assert execution.status is ExecutionStatus.UNKNOWN
        assert request is not None
        assert request.status is RequestStatus.APPROVED
        status, error = derive_status(
            {**state, "execution_plan": result["execution_plan"], "step_results": result["step_results"]}
        )
        assert status == "failed"
        await apply_graph_result(
            session,
            task_id=task_id,
            result={"status": status, "errors": [error] if error else []},
        )
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status.value == "failed"
