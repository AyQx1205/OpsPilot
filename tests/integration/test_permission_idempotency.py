"""权限申请幂等回归：codes 规范化、业务键串行化与正常建单流程。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from app.core.ids import payload_hash
from app.db.models.enums import RequestStatus, TaskStatus
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.session import Database
from app.schemas.request_payload import validate_payload
from app.services import workflow_service as wf
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE = 1
PROJ_B = 2
PERMISSION_POLICY = {"decision": "need_approval", "risk_level": 2}


@pytest.fixture
async def database(settings: Any, clean_db: None) -> Any:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
    try:
        yield db
    finally:
        await db.dispose()


async def _create_task(database: Database) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=ALICE,
                project_id=PROJ_B,
                input_text="权限幂等测试",
                status=TaskStatus.WAITING_APPROVAL,
            )
        )
    return task_id


async def _create_requests(
    database: Database, settings: Any, task_id: uuid.UUID, codes: list[str]
) -> Any:
    async with database.session() as session:
        return await wf.create_requests(
            session,
            task_id=task_id,
            user_id=ALICE,
            project_id=PROJ_B,
            drafts=[
                {
                    "type": "permission",
                    "payload": {"target_user": "erin", "codes": codes},
                }
            ],
            policy=PERMISSION_POLICY,
            settings=settings,
        )


async def _count(database: Database, model: Any, **filters: Any) -> int:
    stmt = select(func.count()).select_from(model)
    for field, value in filters.items():
        stmt = stmt.where(getattr(model, field) == value)
    async with database.session() as session:
        return int(await session.scalar(stmt) or 0)


async def test_codes_order_and_duplicates_are_normalized(
    database: Database, settings: Any
) -> None:
    task_id = await _create_task(database)
    first = await _create_requests(
        database, settings, task_id, ["deploy.trigger", "deploy.request", "deploy.trigger"]
    )
    second = await _create_requests(
        database, settings, task_id, ["deploy.request", "deploy.trigger"]
    )

    assert first.request_ids == second.request_ids
    assert await _count(database, OpRequest, task_id=task_id) == 1
    assert await _count(database, Approval, task_id=task_id) == 1

    async with database.session() as session:
        request = await session.get(OpRequest, first.request_ids[0])
        assert request is not None
        assert request.payload["codes"] == ["deploy.request", "deploy.trigger"]
        expected = validate_payload(
            "permission",
            {"target_user": "erin", "codes": ["deploy.request", "deploy.trigger"]},
        )
        assert request.payload_hash == payload_hash(expected)
        assert request.status is RequestStatus.PENDING_APPROVAL


async def test_codes_whitespace_is_normalized(
    database: Database, settings: Any
) -> None:
    task_id = await _create_task(database)
    created = await _create_requests(
        database, settings, task_id, [" deploy.request ", "deploy.request"]
    )

    async with database.session() as session:
        request = await session.get(OpRequest, created.request_ids[0])
        assert request is not None
        assert request.payload["codes"] == ["deploy.request"]


async def test_different_codes_create_new_requests(
    database: Database, settings: Any
) -> None:
    task_id = await _create_task(database)
    first = await _create_requests(database, settings, task_id, ["deploy.request"])
    second = await _create_requests(database, settings, task_id, ["deploy.trigger"])

    assert first.request_ids != second.request_ids
    assert await _count(database, OpRequest, task_id=task_id) == 2


async def test_concurrent_same_permission_creates_one(
    database: Database, settings: Any
) -> None:
    task_id = await _create_task(database)
    codes = ["deploy.trigger", "deploy.request", "deploy.trigger"]

    async def run() -> Any:
        return await _create_requests(database, settings, task_id, codes)

    first, second = await asyncio.gather(run(), run())

    assert first.request_ids == second.request_ids
    assert await _count(database, OpRequest, task_id=task_id) == 1
    assert await _count(database, Approval, task_id=task_id) == 1
