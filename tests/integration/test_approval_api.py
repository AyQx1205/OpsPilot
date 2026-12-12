"""审批接口集成测试：任务提交 → 审批中断 → 通过/拒绝 → 重复审批 409。

走真实 HTTP 协议（httpx + ASGITransport，同一事件循环）与真实 MCP 工具逻辑
（内存 MCP 会话），因此覆盖了"后台任务触发工作流 + 审批后恢复"的完整链路。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core import clock
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.redis import RedisClient
from app.db.session import Database
from app.main import create_app
from app.mcp.server import database as mcp_database
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, CAROL, DAVE, GRACE = 1, 2, 3, 4, 7
PROJ_A = 1
WINDOW_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
RESOURCE_TEXT = "帮我给项目 A 申请一台 4 核 8G 的测试服务器"


def headers(user_id: int) -> dict[str, str]:
    return {"X-User-Id": str(user_id)}


@pytest.fixture
async def api(settings: Settings, clean_db: None) -> Any:
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)

    app = create_app(settings)
    app.state.database = database
    app.state.redis = RedisClient(settings)
    previous = clock.default_clock()
    clock.set_default_clock(FrozenClock(WINDOW_NOW))
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", timeout=60
        ) as client:
            yield client
    finally:
        clock.set_default_clock(previous)
        mcp_database.clear_session_factory()
        await app.state.redis.close()
        await database.dispose()


@pytest.fixture
def use_caller(monkeypatch: pytest.MonkeyPatch, mcp_caller: Any) -> Any:
    """把 runner 里的 MCP 客户端换成内存实现，避免依赖外部 MCP 端口。"""
    caller = mcp_caller()
    monkeypatch.setattr(
        "app.agent.runner.MCPToolClient.from_settings", lambda *_args, **_kwargs: caller
    )
    return caller


async def submit(api: Any, *, user_id: int, text: str = RESOURCE_TEXT) -> dict[str, Any]:
    response = await api.post(
        "/api/v1/tasks",
        json={"input_text": text, "project_id": PROJ_A},
        headers=headers(user_id),
    )
    assert response.status_code == 202, response.text
    return response.json()


async def test_submit_creates_task_waiting_approval(api: Any, use_caller: Any) -> None:
    async with use_caller:
        task = await submit(api, user_id=BOB)
        detail = await api.get(f"/api/v1/tasks/{task['id']}", headers=headers(BOB))
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "waiting_approval"
        assert body["pending"]["type"] == "approval"
        assert body["intent"] == "resource_request"

        requests = await api.get(
            f"/api/v1/tasks/{task['id']}/requests", headers=headers(BOB)
        )
        assert requests.status_code == 200
        items = requests.json()["items"]
        assert len(items) == 1
        assert items[0]["status"] == "pending_approval"
        assert items[0]["request_no"].startswith("REQ-20261215-")

        executions = await api.get(
            f"/api/v1/tasks/{task['id']}/executions", headers=headers(BOB)
        )
        assert executions.json()["total"] == 0


async def test_approve_executes_and_duplicate_returns_409(
    api: Any, use_caller: Any
) -> None:
    async with use_caller:
        task = await submit(api, user_id=BOB)
        task_id = task["id"]

        approvals = await api.get(
            "/api/v1/approvals",
            params={"task_id": task_id, "status": "pending"},
            headers=headers(ALICE),
        )
        assert approvals.status_code == 200
        approval_items = approvals.json()["items"]
        assert len(approval_items) == 1
        approval_id = approval_items[0]["id"]

        # 开发者无权审批
        forbidden = await api.post(
            f"/api/v1/approvals/{approval_id}/approve",
            json={"comment": "同意"},
            headers=headers(CAROL),
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "APPROVER_NOT_ALLOWED"

        ok = await api.post(
            f"/api/v1/approvals/{approval_id}/approve",
            json={"comment": "同意"},
            headers=headers(ALICE),
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "approved"
        assert ok.json()["resumed"] is True

        detail = await api.get(f"/api/v1/tasks/{task_id}", headers=headers(BOB))
        assert detail.json()["status"] == "succeeded"

        executions = await api.get(
            f"/api/v1/tasks/{task_id}/executions", headers=headers(BOB)
        )
        assert executions.json()["total"] == 1
        assert executions.json()["items"][0]["tool_name"] == "create_resource_request"

        requests = await api.get(
            f"/api/v1/tasks/{task_id}/requests", headers=headers(BOB)
        )
        assert requests.json()["items"][0]["status"] == "succeeded"

        # 重复审批：409，且不产生新的执行
        again = await api.post(
            f"/api/v1/approvals/{approval_id}/approve",
            json={"comment": "再来一次"},
            headers=headers(ALICE),
        )
        assert again.status_code == 409
        assert again.json()["code"] == "APPROVAL_ALREADY_DECIDED"
        executions_after = await api.get(
            f"/api/v1/tasks/{task_id}/executions", headers=headers(BOB)
        )
        assert executions_after.json()["total"] == 1


async def test_reject_ends_task_without_execution(api: Any, use_caller: Any) -> None:
    async with use_caller:
        task = await submit(api, user_id=BOB)
        task_id = task["id"]
        approvals = await api.get(
            "/api/v1/approvals", params={"task_id": task_id}, headers=headers(ALICE)
        )
        approval_id = approvals.json()["items"][0]["id"]

        rejected = await api.post(
            f"/api/v1/approvals/{approval_id}/reject",
            json={"comment": "规格不合理"},
            headers=headers(ALICE),
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"

        detail = await api.get(f"/api/v1/tasks/{task_id}", headers=headers(BOB))
        assert detail.json()["status"] == "failed"
        assert detail.json()["error_code"] == "APPROVAL_REJECTED"

        executions = await api.get(
            f"/api/v1/tasks/{task_id}/executions", headers=headers(BOB)
        )
        assert executions.json()["total"] == 0


async def test_request_listing_respects_project_membership(
    api: Any, use_caller: Any
) -> None:
    async with use_caller:
        await submit(api, user_id=BOB)

        mine = await api.get(
            "/api/v1/requests", params={"mine": True}, headers=headers(BOB)
        )
        assert mine.status_code == 200
        assert mine.json()["total"] == 1

        # dave 是 proj-a 的 viewer，可以看到本项目申请
        dave_view = await api.get(
            "/api/v1/requests", params={"project_id": PROJ_A}, headers=headers(DAVE)
        )
        assert dave_view.status_code == 200
        assert dave_view.json()["total"] == 1

        # grace 不属于 proj-a
        grace_view = await api.get(
            "/api/v1/requests", params={"project_id": PROJ_A}, headers=headers(GRACE)
        )
        assert grace_view.status_code == 403
        assert grace_view.json()["code"] == "PROJECT_FORBIDDEN"


async def test_task_of_other_user_is_hidden(api: Any, use_caller: Any) -> None:
    async with use_caller:
        task = await submit(api, user_id=BOB)
        response = await api.get(
            f"/api/v1/tasks/{task['id']}", headers=headers(GRACE)
        )
        assert response.status_code == 404


async def test_approval_idempotency_on_client_request_id(
    api: Any, use_caller: Any
) -> None:
    async with use_caller:
        payload = {
            "input_text": RESOURCE_TEXT,
            "project_id": PROJ_A,
            "client_request_id": "client-abc-0001",
        }
        first = await api.post("/api/v1/tasks", json=payload, headers=headers(BOB))
        second = await api.post("/api/v1/tasks", json=payload, headers=headers(BOB))
        assert first.status_code == 202
        assert second.status_code == 202
        assert first.json()["id"] == second.json()["id"]
        assert uuid.UUID(first.json()["id"])
