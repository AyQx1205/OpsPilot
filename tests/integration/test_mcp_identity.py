"""MCP 用户身份认证回归：验签、过期、aud/iss、冒充与读取越权。

所有用例走真实 MCP 协议与真实数据库；令牌由测试按生产算法签发。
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
from sqlalchemy import func, select

from app.core import clock
from app.core.ids import canonical_json
from app.db.models.audit import AuditLog
from app.db.models.enums import ResourceStatus, ResourceType, TaskStatus
from app.db.models.resources import Resource
from app.db.models.workflow import Task
from app.db.session import Database
from app.mcp import auth
from app.mcp.auth import (
    TOKEN_AUDIENCE,
    TOKEN_ISSUER,
    TOKEN_VERSION,
    mint_user_token,
)
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2
PROJ_A = 1
SECRET = TEST_MCP_USER_TOKEN_SECRET

RESOURCE_PAYLOAD = {
    "resource_type": "vm",
    "cpu": 4,
    "memory_gb": 8,
    "disk_gb": 100,
    "count": 1,
    "env": "staging",
}


def _encode(payload: dict[str, Any], secret: str = SECRET) -> str:
    body = auth._b64encode(canonical_json(payload).encode("utf-8"))
    return f"{TOKEN_VERSION}.{body}.{auth._sign(body, secret)}"


def _claims(tool: str, **overrides: Any) -> dict[str, Any]:
    issued = int(datetime.now(UTC).timestamp())
    payload: dict[str, Any] = {
        "sub": ALICE,
        "tool": tool,
        "iat": issued,
        "exp": issued + 300,
        "jti": uuid.uuid4().hex,
        "iss": TOKEN_ISSUER,
        "aud": TOKEN_AUDIENCE,
    }
    payload.update(overrides)
    return payload


class Caller:
    """默认按 actor 自动签发令牌；`call_raw` 用于构造非法/缺失凭证场景。"""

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
                actor, tool=name, secret=SECRET
            )
        return await self.call_raw(name, **arguments)

    async def call_raw(self, name: str, **arguments: Any) -> dict[str, Any]:
        assert self._session is not None
        result = await self._session.call_tool(name, arguments)
        payload = result.structuredContent
        if isinstance(payload, dict):
            return payload
        message = " ".join(
            str(getattr(item, "text", "")) for item in (result.content or [])
        )
        return {
            "ok": False,
            "data": None,
            "error": {"code": "PROTOCOL_REJECTED", "message": message},
        }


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


async def _create_task(database: Database, *, user_id: int) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=user_id,
                project_id=PROJ_A,
                input_text="身份认证测试任务",
                status=TaskStatus.QUEUED,
            )
        )
    return task_id


async def _allocated_count(database: Database) -> int:
    async with database.session() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(Resource)
                .where(
                    Resource.project_id == PROJ_A,
                    Resource.type == ResourceType.VM,
                    Resource.status == ResourceStatus.ALLOCATED,
                )
            )
            or 0
        )


async def test_valid_token_allows_read(mcp_env: Any) -> None:
    async with Caller() as caller:
        result = await caller.call(
            "query_resource", actor=ALICE, resource_type="vm", status="available"
        )

    assert result["ok"] is True, result
    assert result["data"]["total"] == 5


async def test_missing_token_is_rejected(mcp_env: Any) -> None:
    async with Caller() as caller:
        result = await caller.call_raw(
            "query_resource", actor=ALICE, resource_type="vm"
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PROTOCOL_REJECTED"
    assert "actor_token" in result["error"]["message"]


async def test_bad_signature_is_rejected(mcp_env: Any) -> None:
    token = mint_user_token(ALICE, tool="query_resource", secret=SECRET)
    replacement = "a" if token[-1] != "a" else "b"
    async with Caller() as caller:
        result = await caller.call_raw(
            "query_resource",
            actor=ALICE,
            resource_type="vm",
            actor_token=token[:-1] + replacement,
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "UNAUTHORIZED"


async def test_expired_token_is_rejected(mcp_env: Any) -> None:
    token = mint_user_token(
        ALICE,
        tool="query_resource",
        secret=SECRET,
        now=clock.now() - timedelta(hours=1),
    )
    async with Caller() as caller:
        result = await caller.call_raw(
            "query_resource", actor=ALICE, resource_type="vm", actor_token=token
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "TOKEN_EXPIRED"


async def test_not_yet_valid_token_is_rejected(mcp_env: Any) -> None:
    token = mint_user_token(
        ALICE,
        tool="query_resource",
        secret=SECRET,
        now=clock.now() + timedelta(minutes=10),
    )
    async with Caller() as caller:
        result = await caller.call_raw(
            "query_resource", actor=ALICE, resource_type="vm", actor_token=token
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.parametrize(
    "overrides",
    [{"aud": "other-service"}, {"iss": "other-issuer"}, {"jti": ""}],
    ids=["audience", "issuer", "missing-jti"],
)
async def test_invalid_claims_are_rejected(
    mcp_env: Any, overrides: dict[str, Any]
) -> None:
    token = _encode(_claims("query_resource", **overrides))
    async with Caller() as caller:
        result = await caller.call_raw(
            "query_resource", actor=ALICE, resource_type="vm", actor_token=token
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "UNAUTHORIZED"


async def test_actor_mismatch_is_rejected(mcp_env: Any) -> None:
    token = mint_user_token(ALICE, tool="query_resource", secret=SECRET)
    async with Caller() as caller:
        result = await caller.call_raw(
            "query_resource", actor=BOB, resource_type="vm", actor_token=token
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "UNAUTHORIZED"


async def test_token_is_bound_to_tool(mcp_env: Any) -> None:
    read_token = mint_user_token(ALICE, tool="query_resource", secret=SECRET)
    async with Caller() as caller:
        read_via_other_tool = await caller.call_raw(
            "query_deployment",
            actor=ALICE,
            project_id=PROJ_A,
            actor_token=read_token,
        )
        read_token_on_write = await caller.call_raw(
            "create_resource_request",
            actor=ALICE,
            request_id=1,
            project_id=PROJ_A,
            resource_type="vm",
            cpu=4,
            memory_gb=8,
            disk_gb=100,
            count=1,
            env="staging",
            idempotency_key="identity-tool-binding-01",
            actor_token=read_token,
        )

    assert read_via_other_tool["error"]["code"] == "UNAUTHORIZED"
    assert read_token_on_write["error"]["code"] == "UNAUTHORIZED"


async def test_user_a_cannot_read_user_b_task_audit(mcp_env: Any) -> None:
    task_id = await _create_task(mcp_env, user_id=BOB)
    async with Caller() as caller:
        result = await caller.call(
            "query_operation_history", actor=ALICE, task_id=str(task_id)
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "NOT_FOUND"


async def test_user_a_cannot_execute_user_b_request(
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
            idempotency_key="identity-cross-user-01",
        )

    assert result["ok"] is False, result
    assert result["error"]["code"] == "PERMISSION_DENIED"
    assert await _allocated_count(mcp_env) == 2


async def test_owner_can_execute_own_approved_request(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        result = await caller.call(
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
            idempotency_key="identity-owner-ok-01",
        )

    assert result["ok"] is True, result
    assert await _allocated_count(mcp_env) == 3


async def test_token_is_not_persisted_in_audit(
    mcp_env: Any, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    token = mint_user_token(
        ALICE, tool="create_resource_request", secret=SECRET
    )
    async with Caller() as caller:
        result = await caller.call_raw(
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
            idempotency_key="identity-audit-token-01",
            actor_token=token,
        )
        # 触发一次拒绝审计，确认拒绝路径也不落令牌
        await caller.call_raw(
            "query_resource",
            actor=ALICE,
            resource_type="vm",
            actor_token=token[:-1] + ("a" if token[-1] != "a" else "b"),
        )

    assert result["ok"] is True, result
    async with mcp_env.session() as session:
        details = list((await session.scalars(select(AuditLog.detail))).all())
    assert details
    serialized = str(details)
    assert token not in serialized
