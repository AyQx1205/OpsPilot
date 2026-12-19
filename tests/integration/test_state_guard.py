"""状态机守卫回归：clarify 状态、恢复中断类型、建单决策 fail-closed。

对应自检清单 #11 / #14。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from app.agent.runner import ApprovalNotResolved, StaleAction, run_task
from app.core import clock
from app.core.config import Settings
from app.core.errors import ConflictError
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
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

BOB = 2
PROJ_A = 1
CLARIFY_VALUES = {"project_id": PROJ_A, "service_name": "order-service"}


def headers(user_id: int) -> dict[str, str]:
    return {"X-User-Id": str(user_id)}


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


async def _create_task(
    database: Database,
    *,
    status: TaskStatus,
    pending: dict[str, Any] | None = None,
) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                input_text="状态守卫回归",
                status=status,
                pending=pending or {},
            )
        )
    return task_id


async def test_clarify_rejects_non_waiting_input(
    api: Any, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = await _create_task(
        database, status=TaskStatus.WAITING_APPROVAL, pending={"type": "approval"}
    )
    calls: list[Any] = []
    monkeypatch.setattr(
        "app.api.v1.tasks.enqueue_clarify", lambda *args, **kwargs: calls.append(args)
    )

    response = await api.post(
        f"/api/v1/tasks/{task_id}/clarify",
        json={"values": CLARIFY_VALUES, "resume_token": "any-token-value"},
        headers=headers(BOB),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "TASK_NOT_RESUMABLE"
    assert calls == []


async def test_clarify_accepts_waiting_input(
    api: Any, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "clarify-token-accept-1"
    task_id = await _create_task(
        database,
        status=TaskStatus.WAITING_INPUT,
        pending={"type": "clarify", "resume_token": token},
    )
    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.clarify_token = token
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "app.api.v1.tasks.enqueue_clarify",
        lambda task, version, settings, background: calls.append((task, version)),
    )

    response = await api.post(
        f"/api/v1/tasks/{task_id}/clarify",
        json={"values": CLARIFY_VALUES, "resume_token": token},
        headers=headers(BOB),
    )

    assert response.status_code == 202
    assert len(calls) == 1
    assert calls[0][0] == str(task_id)
    assert calls[0][1] >= 1


async def test_clarify_token_is_single_use(
    api: Any, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一个 resume_token 只能接受一次；迟到的重复提交返回 409 且不产生第二个动作。"""
    token = "clarify-token-single-use"
    task_id = await _create_task(
        database,
        status=TaskStatus.WAITING_INPUT,
        pending={"type": "clarify", "resume_token": token},
    )
    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.clarify_token = token
        task.action = "idle"
        task.action_version = 2
    calls: list[int] = []
    monkeypatch.setattr(
        "app.api.v1.tasks.enqueue_clarify",
        lambda task, version, settings, background: calls.append(version),
    )

    first, replay = await asyncio.gather(
        api.post(
            f"/api/v1/tasks/{task_id}/clarify",
            json={"values": CLARIFY_VALUES, "resume_token": token},
            headers=headers(BOB),
        ),
        api.post(
            f"/api/v1/tasks/{task_id}/clarify",
            json={"values": CLARIFY_VALUES, "resume_token": token},
            headers=headers(BOB),
        ),
    )
    codes = sorted([first.status_code, replay.status_code])
    assert codes == [202, 409], (first.text, replay.text)
    assert len(calls) == 1

    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.action == "clarify_resume"
        assert task.action_version == 3
        assert task.clarify_token is None


async def test_runner_rejects_mismatched_action(
    database: Database, settings: Settings
) -> None:
    # action=clarify_resume 但任务实际在等待审批 → 409
    approval_task = await _create_task(
        database, status=TaskStatus.WAITING_APPROVAL, pending={"type": "approval"}
    )
    async with database.session() as session:
        task = await session.get(Task, approval_task)
        assert task is not None
        task.action = "clarify_resume"
        task.action_version = 1
    with pytest.raises(ConflictError) as approval_mismatch:
        await run_task(str(approval_task), settings=settings)
    assert approval_mismatch.value.code == "TASK_NOT_RESUMABLE"

    # action=approval_resume 但任务实际在等待澄清 → 409
    clarify_task = await _create_task(
        database, status=TaskStatus.WAITING_INPUT, pending={"type": "clarify"}
    )
    async with database.session() as session:
        task = await session.get(Task, clarify_task)
        assert task is not None
        task.action = "approval_resume"
        task.action_version = 1
    with pytest.raises(ConflictError) as clarify_mismatch:
        await run_task(str(clarify_task), settings=settings)
    assert clarify_mismatch.value.code == "TASK_NOT_RESUMABLE"

    # 历史脏数据：action=idle 但状态仍是 waiting_approval，不能按初始 run 重跑
    legacy_task = await _create_task(database, status=TaskStatus.WAITING_APPROVAL)
    with pytest.raises(ConflictError):
        await run_task(str(legacy_task), settings=settings)


async def test_runner_rejects_stale_action_version(
    database: Database, settings: Settings
) -> None:
    """消息携带落后的 action_version 时安全跳过，不改变任何状态。"""
    task_id = await _create_task(
        database, status=TaskStatus.WAITING_APPROVAL, pending={"type": "approval"}
    )
    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.action = "approval_resume"
        task.action_version = 5
    with pytest.raises(StaleAction) as excinfo:
        await run_task(str(task_id), action_version=4, settings=settings)
    assert excinfo.value.code == "TASK_ACTION_STALE"

    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.WAITING_APPROVAL
        assert task.action == "approval_resume"
        assert task.action_version == 5


async def test_runner_requires_committed_decision(
    database: Database, settings: Settings
) -> None:
    """审批仍 pending 时，新的唤醒信号也不能恢复（决定未落库）。"""
    task_id = await _create_task(
        database, status=TaskStatus.WAITING_APPROVAL, pending={"type": "approval"}
    )
    async with database.session() as session:
        request = OpRequest(
            request_no=f"REQ-GUARD-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            type=RequestType.RESOURCE,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"resource_type": "vm"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.PENDING_APPROVAL,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add(request)
        await session.flush()
        session.add(
            Approval(
                request_id=request.id,
                task_id=task_id,
                status=ApprovalStatus.PENDING,
                required_role=UserRole.MAINTAINER,
                expires_at=clock.now() + timedelta(hours=1),
            )
        )

    async with database.session() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        task.action = "approval_resume"
        task.action_version = 1
        task.status = TaskStatus.QUEUED
    with pytest.raises(ApprovalNotResolved) as excinfo:
        await run_task(str(task_id), settings=settings)
    assert excinfo.value.code == "APPROVAL_NOT_RESOLVED"
    assert excinfo.value.details["reason"] == "APPROVAL_PENDING"


@pytest.mark.parametrize("decision", ["deny", "", "unknown"])
async def test_create_requests_rejects_unexpected_decision(
    database: Database, settings: Settings, decision: str
) -> None:
    task_id = await _create_task(database, status=TaskStatus.RUNNING)
    drafts = [
        {
            "type": "resource",
            "payload": {
                "resource_type": "vm",
                "cpu": 4,
                "memory_gb": 8,
                "disk_gb": 100,
                "count": 1,
                "env": "staging",
            },
        }
    ]

    async with database.session() as session:
        with pytest.raises(ValueError, match="fail-closed"):
            await wf.create_requests(
                session,
                task_id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                drafts=drafts,
                policy={"decision": decision, "risk_level": 2},
                settings=settings,
            )

    async with database.session() as session:
        count = await session.scalar(select(func.count()).select_from(OpRequest))
    assert count == 0


async def test_create_requests_allows_known_decision(
    database: Database, settings: Settings
) -> None:
    task_id = await _create_task(database, status=TaskStatus.RUNNING)
    drafts = [
        {
            "type": "resource",
            "payload": {
                "resource_type": "vm",
                "cpu": 4,
                "memory_gb": 8,
                "disk_gb": 100,
                "count": 1,
                "env": "staging",
            },
        }
    ]

    async with database.session() as session:
        created = await wf.create_requests(
            session,
            task_id=task_id,
            user_id=BOB,
            project_id=PROJ_A,
            drafts=drafts,
            policy={"decision": "allow", "risk_level": 2},
            settings=settings,
        )

    assert len(created.request_ids) == 1
    async with database.session() as session:
        request = await session.get(OpRequest, created.request_ids[0])
        assert request is not None
        assert request.status == RequestStatus.APPROVED
