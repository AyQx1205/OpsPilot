"""批次 1 鉴权回归：幂等归属、建任务成员校验、自审批、MCP 全局查询越权。

对应自检清单 #4 / #5 / #6 / #3，全部走真实 HTTP / MCP 协议与真实数据库。
"""

from __future__ import annotations

import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import TEST_MCP_USER_TOKEN_SECRET
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy import func, select

from app.core.config import Settings
from app.core.redis import RedisClient
from app.db.models.enums import (
    ApprovalStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.session import Database
from app.main import create_app
from app.mcp.auth import mint_user_token
from app.mcp.server import database as mcp_database
from app.mcp.server.app import mcp
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, CAROL, DAVE, GRACE = 1, 2, 3, 4, 7
PROJ_A = 1
FUTURE = datetime(2099, 1, 1, tzinfo=UTC)


def headers(user_id: int) -> dict[str, str]:
    return {"X-User-Id": str(user_id)}


class Caller:
    """内存 MCP 会话：保留 JSON 信封，便于断言错误码。"""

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
async def database(settings: Settings, clean_db: None) -> Any:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
    try:
        yield db
    finally:
        await db.dispose()


@pytest.fixture
async def redis(settings: Settings) -> Any:
    client = RedisClient(settings)
    try:
        yield client
    finally:
        await client.close()


@pytest.fixture
async def api(settings: Settings, database: Database, redis: RedisClient) -> Any:
    application = create_app(settings)
    application.state.database = database
    application.state.redis = redis
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=30
    ) as client:
        yield client


async def test_client_request_id_is_bound_to_owner(
    api: Any, redis: RedisClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4：他人复用 client_request_id 不得拿到首次任务，Redis/DB 两条路径都要拦。"""
    monkeypatch.setattr("app.api.v1.tasks.enqueue_run", lambda *_args, **_kwargs: "inline")
    payload = {
        "input_text": "帮我给项目 A 申请一台 4 核 8G 的测试服务器",
        "project_id": PROJ_A,
        "client_request_id": "authz-idem-0001",
    }
    first = await api.post("/api/v1/tasks", json=payload, headers=headers(BOB))
    assert first.status_code == 202, first.text
    task_id = first.json()["id"]

    # Redis 快路径：carol 复用 bob 的键
    cached_hit = await api.post("/api/v1/tasks", json=payload, headers=headers(CAROL))
    assert cached_hit.status_code == 409
    assert cached_hit.json()["code"] == "CLIENT_REQUEST_ID_CONFLICT"
    assert task_id not in cached_hit.text

    # 清掉 Redis 后回落数据库唯一约束路径
    await redis.delete(redis.key("idem:client_request:authz-idem-0001"))
    db_hit = await api.post("/api/v1/tasks", json=payload, headers=headers(DAVE))
    assert db_hit.status_code == 409
    assert db_hit.json()["code"] == "CLIENT_REQUEST_ID_CONFLICT"
    assert task_id not in db_hit.text

    # 原任务仍只对 bob 与同项目成员可见，项目外用户不可见
    assert (await api.get(f"/api/v1/tasks/{task_id}", headers=headers(BOB))).status_code == 200
    assert (
        await api.get(f"/api/v1/tasks/{task_id}", headers=headers(GRACE))
    ).status_code == 404


async def test_non_member_cannot_create_task(
    api: Any, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#6：非项目成员不得在他人项目下建任务（且不得残留任务行）。"""
    monkeypatch.setattr("app.api.v1.tasks.enqueue_run", lambda *_args, **_kwargs: "inline")
    response = await api.post(
        "/api/v1/tasks",
        json={"input_text": "越权建任务", "project_id": PROJ_A},
        headers=headers(GRACE),
    )
    assert response.status_code == 403
    assert response.json()["code"] == "PROJECT_FORBIDDEN"

    async with database.session() as session:
        count = await session.scalar(
            select(func.count()).select_from(Task).where(Task.user_id == GRACE)
        )
    assert count == 0


async def _insert_pending_approval(database: Database, request_type: RequestType) -> int:
    """直接造一张待审批申请单，把审批人固定为申请人本人。"""
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=ALICE,
                project_id=PROJ_A,
                input_text="自审批回归",
                status=TaskStatus.WAITING_APPROVAL,
            )
        )
        await session.flush()
        request = OpRequest(
            request_no=f"REQ-AUTHZ-{uuid.uuid4().hex[:10]}",
            task_id=task_id,
            type=request_type,
            project_id=PROJ_A,
            applicant_id=ALICE,
            payload={"service": "order-service", "env": "staging"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.PENDING_APPROVAL,
            risk_level=3,
            approval_required=True,
            policy_report={},
        )
        session.add(request)
        await session.flush()
        approval = Approval(
            request_id=request.id,
            task_id=task_id,
            status=ApprovalStatus.PENDING,
            required_role=UserRole.OWNER,
            expires_at=FUTURE,
        )
        session.add(approval)
        await session.flush()
        approval_id = int(approval.id)
    return approval_id


@pytest.mark.parametrize("request_type", [RequestType.DEPLOY, RequestType.RESOURCE])
async def test_self_approval_is_forbidden_for_all_types(
    api: Any, database: Database, request_type: RequestType
) -> None:
    """#5：deploy/resource 与 permission 一样，申请人不得审批自己的申请。"""
    approval_id = await _insert_pending_approval(database, request_type)
    response = await api.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json={"comment": "自己批自己"},
        headers=headers(ALICE),
    )
    assert response.status_code == 403
    assert response.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

    async with database.session() as session:
        approval = await session.get(Approval, approval_id)
        assert approval is not None
        assert approval.status == ApprovalStatus.PENDING


async def test_query_resource_without_project_is_scoped(database: Database) -> None:
    """#3：不带 project_id 时只能看到"自己参与的项目 + 未分配公共池"。"""
    mcp_database.use_session_factory(database.session_factory)
    try:
        async with Caller() as caller:
            dave = await caller.call("query_resource", actor=DAVE, resource_type="vm")
            grace = await caller.call("query_resource", actor=GRACE, resource_type="vm")
    finally:
        mcp_database.clear_session_factory()

    assert dave["ok"] is True
    dave_items = dave["data"]["items"]
    assert dave_items
    assert {item["project_id"] for item in dave_items} <= {None, PROJ_A}
    dave_codes = {item["code"] for item in dave_items}
    assert "vm-stg-0003" not in dave_codes  # 已分配给 proj-b
    assert "vm-prd-0001" not in dave_codes  # 已分配给 proj-c
    assert "vm-stg-0001" in dave_codes  # 自己项目 proj-a 可见

    assert grace["ok"] is True
    grace_codes = {item["code"] for item in grace["data"]["items"]}
    assert "vm-prd-0001" in grace_codes  # 自己项目 proj-c 可见
    assert "vm-stg-0001" not in grace_codes  # 他人项目 proj-a 不可见
