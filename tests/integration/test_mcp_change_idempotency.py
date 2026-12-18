"""变更申请业务幂等回归：同任务同 payload 只允许一条申请。

唯一键 (task_id, type, payload_hash) 由数据库唯一索引保障；
重复请求返回已有记录，不重复创建申请/审批，也不触发任何写操作。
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

from app.core.ids import payload_hash
from app.db.models.access import Deployment
from app.db.models.enums import ProjectEnv, RequestStatus, RequestType, TaskStatus
from app.db.models.workflow import Approval, Execution, OpRequest, Task
from app.db.repositories.workflow import OpRequestRepository
from app.db.session import Database
from app.mcp.auth import mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

BOB = 2
PROJ_B = 2
SECRET = TEST_MCP_USER_TOKEN_SECRET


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
                actor, tool=name, secret=SECRET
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


async def _create_task(database: Database, *, user_id: int = BOB) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=user_id,
                project_id=PROJ_B,
                input_text="变更幂等测试任务",
                status=TaskStatus.WAITING_APPROVAL,
            )
        )
    return task_id


def _change_args(
    task_id: uuid.UUID,
    key: str,
    *,
    version: str = "v1.4.2",
    service_name: str = "order-service",
    env: str = "staging",
    actor: int = BOB,
) -> dict[str, Any]:
    return {
        "actor": actor,
        "task_id": str(task_id),
        "project_id": PROJ_B,
        "service_name": service_name,
        "env": env,
        "version": version,
        "reason": "幂等回归",
        "idempotency_key": key,
    }


async def _count(database: Database, model: Any, **filters: Any) -> int:
    stmt = select(func.count()).select_from(model)
    for field, value in filters.items():
        stmt = stmt.where(getattr(model, field) == value)
    async with database.session() as session:
        return int(await session.scalar(stmt) or 0)


async def test_same_key_replays_first_result(mcp_env: Any) -> None:
    task_id = await _create_task(mcp_env)
    arguments = _change_args(task_id, "chg-idem-same-key-01")

    async with Caller() as caller:
        first = await caller.call("create_change_request", **arguments)
        replay = await caller.call("create_change_request", **arguments)

    assert first["ok"] is True, first
    assert first["data"]["deduplicated"] is False
    assert replay["ok"] is True, replay
    assert replay["meta"]["replayed"] is True
    assert replay["data"]["change_id"] == first["data"]["change_id"]
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 1
    assert await _count(mcp_env, Approval, task_id=task_id) == 1


async def test_same_payload_different_key_is_deduplicated(mcp_env: Any) -> None:
    task_id = await _create_task(mcp_env)

    async with Caller() as caller:
        first = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-key-a1")
        )
        second = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-key-a2")
        )

    assert first["ok"] is True, first
    assert second["ok"] is True, second
    assert second["data"]["deduplicated"] is True
    assert second["data"]["status"] == RequestStatus.PENDING_APPROVAL.value
    assert second["data"]["change_id"] == first["data"]["change_id"]
    assert second["data"]["request_no"] == first["data"]["request_no"]
    assert second["data"]["task_id"] == str(task_id)
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 1
    assert await _count(mcp_env, Approval, task_id=task_id) == 1
    # 重复请求不得触发任何 MCP 写操作（无执行台账、部署版本不变）
    assert await _count(mcp_env, Execution) == 0
    async with mcp_env.session() as session:
        deployment = await session.scalar(
            select(Deployment).where(
                Deployment.project_id == PROJ_B,
                Deployment.service_name == "order-service",
                Deployment.env == ProjectEnv.STAGING,
            )
        )
        assert deployment is not None
        assert deployment.current_version == "v1.3.9"


async def test_same_task_different_payload_creates_new_request(mcp_env: Any) -> None:
    task_id = await _create_task(mcp_env)

    async with Caller() as caller:
        first = await caller.call(
            "create_change_request",
            **_change_args(task_id, "chg-idem-version-01", version="v1.4.2"),
        )
        second = await caller.call(
            "create_change_request",
            **_change_args(task_id, "chg-idem-version-02", version="v1.3.9"),
        )

    assert first["ok"] is True, first
    assert second["ok"] is True, second
    assert second["data"]["deduplicated"] is False
    assert second["data"]["change_id"] != first["data"]["change_id"]
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 2


async def test_different_task_same_payload_creates_new_request(mcp_env: Any) -> None:
    first_task = await _create_task(mcp_env)
    second_task = await _create_task(mcp_env)

    async with Caller() as caller:
        first = await caller.call(
            "create_change_request", **_change_args(first_task, "chg-idem-task-01")
        )
        second = await caller.call(
            "create_change_request", **_change_args(second_task, "chg-idem-task-02")
        )

    assert first["ok"] is True, first
    assert second["ok"] is True, second
    assert second["data"]["deduplicated"] is False
    assert second["data"]["change_id"] != first["data"]["change_id"]
    assert await _count(mcp_env, OpRequest) == 2


async def test_payload_field_order_is_normalized(mcp_env: Any) -> None:
    """数据库里已存在字段顺序不同但内容等价的申请时，必须识别为重复。"""
    task_id = await _create_task(mcp_env)
    scrambled = {
        "version": "v1.4.2",
        "rollback_version": None,
        "env": "staging",
        "service_name": "order-service",
    }
    normal = {
        "service_name": "order-service",
        "env": "staging",
        "version": "v1.4.2",
        "rollback_version": None,
    }
    assert payload_hash(scrambled) == payload_hash(normal)

    async with mcp_env.session() as session:
        existing = OpRequest(
            request_no=f"CHG-ORDER-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            type=RequestType.DEPLOY,
            project_id=PROJ_B,
            applicant_id=BOB,
            payload=scrambled,
            payload_hash=payload_hash(scrambled),
            status=RequestStatus.PENDING_APPROVAL,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add(existing)
        await session.flush()
        existing_id = int(existing.id)

    async with Caller() as caller:
        result = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-order-01")
        )

    assert result["ok"] is True, result
    assert result["data"]["deduplicated"] is True
    assert result["data"]["change_id"] == existing_id
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 1


async def test_concurrent_same_payload_creates_only_one(mcp_env: Any) -> None:
    task_id = await _create_task(mcp_env)
    keys = [f"chg-idem-concurrent-{index}" for index in range(4)]

    async def run(key: str) -> dict[str, Any]:
        async with Caller() as caller:
            return await caller.call(
                "create_change_request", **_change_args(task_id, key)
            )

    results = await asyncio.gather(*(run(key) for key in keys))

    assert all(item["ok"] is True for item in results), results
    change_ids = {item["data"]["change_id"] for item in results}
    assert len(change_ids) == 1
    assert sum(1 for item in results if not item["data"]["deduplicated"]) == 1
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 1
    assert await _count(mcp_env, Approval, task_id=task_id) == 1


async def test_unique_conflict_falls_back_to_existing(
    mcp_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟前置查询漏判（并发窗口），唯一索引冲突后必须回查并返回已有记录。"""
    task_id = await _create_task(mcp_env)
    async with Caller() as caller:
        first = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-conflict-01")
        )
    assert first["ok"] is True, first

    original = OpRequestRepository.find_same
    calls = {"count": 0}

    async def flaky_find_same(self: Any, **kwargs: Any) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return await original(self, **kwargs)

    monkeypatch.setattr(OpRequestRepository, "find_same", flaky_find_same)

    async with Caller() as caller:
        second = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-conflict-02")
        )

    assert second["ok"] is True, second
    assert second["data"]["deduplicated"] is True
    assert second["data"]["change_id"] == first["data"]["change_id"]
    assert calls["count"] >= 2
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 1


@pytest.mark.parametrize(
    "status",
    [RequestStatus.REJECTED, RequestStatus.EXPIRED, RequestStatus.APPROVED],
    ids=["rejected", "expired", "approved"],
)
async def test_existing_status_is_returned(
    mcp_env: Any, status: RequestStatus
) -> None:
    task_id = await _create_task(mcp_env)
    async with Caller() as caller:
        first = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-status-01")
        )
    assert first["ok"] is True, first

    async with mcp_env.session() as session:
        change = await session.get(OpRequest, first["data"]["change_id"])
        assert change is not None
        change.status = status

    async with Caller() as caller:
        duplicate = await caller.call(
            "create_change_request", **_change_args(task_id, "chg-idem-status-02")
        )

    assert duplicate["ok"] is True, duplicate
    assert duplicate["data"]["deduplicated"] is True
    assert duplicate["data"]["status"] == status.value
    assert duplicate["data"]["change_id"] == first["data"]["change_id"]
    assert await _count(mcp_env, OpRequest, task_id=task_id) == 1
