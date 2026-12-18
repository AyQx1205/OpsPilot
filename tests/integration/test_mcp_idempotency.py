"""MCP 幂等键绑定回归：同键换人 / 换参必须拒绝，且不得返回首次结果。

对应自检清单 #1。服务端通过 `database.use_session_factory` 注入测试库会话。
"""

from __future__ import annotations

import json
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

ALICE, BOB, CAROL = 1, 2, 3
PROJ_A = 1
IDEMPOTENCY_KEY = "idem-binding-0001"


class Caller:
    """内存 MCP 会话：保留 JSON 信封以便断言错误码与 data。"""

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


async def _fetchval(dsn: str, sql: str, *args: Any) -> Any:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


RESOURCE_PAYLOAD = {
    "resource_type": "vm",
    "cpu": 4,
    "memory_gb": 8,
    "disk_gb": 100,
    "count": 1,
    "env": "staging",
}


def _arguments(request_id: int, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "actor": ALICE,
        "request_id": request_id,
        "project_id": PROJ_A,
        "resource_type": "vm",
        "cpu": 4,
        "memory_gb": 8,
        "disk_gb": 100,
        "count": 1,
        "env": "staging",
        "idempotency_key": IDEMPOTENCY_KEY,
    }
    arguments.update(overrides)
    return arguments


async def _allocated_count(dsn: str) -> Any:
    return await _fetchval(
        dsn,
        "select count(*) from resources "
        "where project_id = $1 and type = 'vm' and status = 'allocated'",
        PROJ_A,
    )


async def test_same_actor_and_arguments_replays_once(
    mcp_env: Any, db_dsn: str, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        first = await caller.call("create_resource_request", **_arguments(request_id))
        replay = await caller.call("create_resource_request", **_arguments(request_id))

    assert first["ok"] is True, first
    assert replay["ok"] is True, replay
    assert replay["meta"]["replayed"] is True
    assert replay["data"]["resource_ids"] == first["data"]["resource_ids"]
    assert await _allocated_count(db_dsn) == 3


async def test_same_key_with_other_actor_is_rejected(
    mcp_env: Any, db_dsn: str, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=BOB,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        first = await caller.call(
            "create_resource_request", **_arguments(request_id, actor=BOB)
        )
        reused = await caller.call(
            "create_resource_request", **_arguments(request_id, actor=CAROL)
        )

    assert first["ok"] is True, first
    assert reused["ok"] is False, reused
    assert reused["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert reused["data"] is None
    assert "resource_ids" not in json.dumps(reused, ensure_ascii=False)
    # 换人复用不得产生第二次分配，也不得新增审计
    assert await _allocated_count(db_dsn) == 3
    assert (
        await _fetchval(
            db_dsn,
            "select count(*) from audit_logs where action = 'mcp.create_resource_request'",
        )
        == 1
    )
    assert (
        await _fetchval(
            db_dsn,
            "select count(*) from audit_logs "
            "where action = 'mcp.create_resource_request.rejected'",
        )
        == 1
    )


async def test_same_key_with_changed_arguments_is_rejected(
    mcp_env: Any, db_dsn: str, approved_request_factory: Any
) -> None:
    request_id = await approved_request_factory(
        mcp_env,
        actor_id=ALICE,
        project_id=PROJ_A,
        request_type="resource",
        payload=RESOURCE_PAYLOAD,
    )
    async with Caller() as caller:
        first = await caller.call("create_resource_request", **_arguments(request_id))
        changed = await caller.call(
            "create_resource_request", **_arguments(request_id, count=2)
        )

    assert first["ok"] is True, first
    assert changed["ok"] is False, changed
    assert changed["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert changed["data"] is None
    assert await _allocated_count(db_dsn) == 3
