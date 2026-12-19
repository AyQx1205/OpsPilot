"""任务失败收尾回归：worker 异常、锁冲突、终态不可回退。

对应自检清单 #9 / #10 / #12。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from app.core.errors import ConflictError
from app.db.models.enums import TaskEventType, TaskStatus
from app.db.models.workflow import Task, TaskEvent
from app.db.session import Database
from app.services import task_dispatch
from app.services.seed_service import seed_all
from app.services.task_service import apply_graph_result

pytestmark = pytest.mark.integration

BOB = 2
PROJ_A = 1


@pytest.fixture
async def database(settings: Any, clean_db: None) -> Any:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
    try:
        yield db
    finally:
        await db.dispose()


async def _create_task(
    database: Database, *, status: TaskStatus = TaskStatus.QUEUED
) -> uuid.UUID:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                input_text="失败收尾回归",
                status=status,
            )
        )
    return task_id


async def _state(
    settings: Any, task_id: str
) -> tuple[TaskStatus, str | None, datetime | None, int]:
    db = Database(settings)
    try:
        async with db.session() as session:
            task = await session.get(Task, uuid.UUID(task_id))
            assert task is not None
            errors = await session.scalar(
                select(func.count())
                .select_from(TaskEvent)
                .where(
                    TaskEvent.task_id == task.id,
                    TaskEvent.event_type == TaskEventType.ERROR,
                )
            )
            return task.status, task.error_code, task.finished_at, int(errors or 0)
    finally:
        await db.dispose()


async def test_mark_task_failed_sets_terminal_fields_and_event(
    database: Database, settings: Any
) -> None:
    task_id = await _create_task(database)

    await task_dispatch.mark_task_failed(
        settings, str(task_id), "WORKFLOW_ERROR", "工作流执行异常"
    )
    status, code, finished, errors = await _state(settings, str(task_id))
    assert status is TaskStatus.FAILED
    assert code == "WORKFLOW_ERROR"
    assert finished is not None
    assert errors == 1

    # 再次收尾不得覆盖首次错误码，也不得追加事件
    await task_dispatch.mark_task_failed(
        settings, str(task_id), "RESUME_ERROR", "工作流恢复失败"
    )
    status, code, finished, errors = await _state(settings, str(task_id))
    assert status is TaskStatus.FAILED
    assert code == "WORKFLOW_ERROR"
    assert finished is not None
    assert errors == 1


async def test_mark_task_failed_skips_succeeded(database: Database, settings: Any) -> None:
    task_id = await _create_task(database, status=TaskStatus.SUCCEEDED)

    await task_dispatch.mark_task_failed(
        settings, str(task_id), "WORKFLOW_ERROR", "迟到的失败兜底"
    )

    status, code, finished, errors = await _state(settings, str(task_id))
    assert status is TaskStatus.SUCCEEDED
    assert code is None
    assert finished is None
    assert errors == 0


def test_worker_exception_marks_task_failed(
    settings: Any, clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Celery 路径异常时必须落 failed + finished_at + ERROR 事件。"""
    from app.worker import tasks as worker_tasks

    async def _prepare() -> str:
        db = Database(settings)
        try:
            async with db.session() as session:
                await seed_all(session)
                task = Task(
                    id=uuid.uuid4(),
                    user_id=BOB,
                    project_id=PROJ_A,
                    input_text="worker 失败回归",
                    status=TaskStatus.QUEUED,
                    action="run",
                    action_version=1,
                )
                session.add(task)
                await session.flush()
                return str(task.id)
        finally:
            await db.dispose()

    task_id = asyncio.run(_prepare())

    async def _boom(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("graph crashed")

    monkeypatch.setattr(worker_tasks, "run_task", _boom)
    monkeypatch.setattr(worker_tasks, "_settings", lambda: settings)

    with pytest.raises(RuntimeError):
        worker_tasks.run_workflow(task_id, None)

    status, code, finished, errors = asyncio.run(_state(settings, task_id))
    assert status is TaskStatus.FAILED
    assert code == "WORKFLOW_ERROR"
    assert finished is not None
    assert errors == 1


async def test_resume_lock_conflict_keeps_task_resumable(
    database: Database, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁冲突只说明有执行者在跑，任务应保持 waiting_approval 以便重试。"""
    task_id = await _create_task(database, status=TaskStatus.WAITING_APPROVAL)

    async def _locked(*_: Any, **__: Any) -> None:
        raise ConflictError("任务正在执行中", code="TASK_LOCKED")

    monkeypatch.setattr(task_dispatch, "run_with_compatible_loop", _locked)
    await task_dispatch.resume_inline(str(task_id), 1, settings)

    status, code, finished, errors = await _state(settings, str(task_id))
    assert status is TaskStatus.WAITING_APPROVAL
    assert code is None
    assert finished is None
    assert errors == 0


async def test_apply_graph_result_does_not_overwrite_terminal(database: Database) -> None:
    failed_id = await _create_task(database, status=TaskStatus.FAILED)
    async with database.session() as session:
        task = await session.get(Task, failed_id)
        assert task is not None
        task.error_code = "APPROVAL_TIMEOUT"

    async with database.session() as session:
        result = await apply_graph_result(
            session, task_id=failed_id, result={"status": "succeeded", "final_answer": "late"}
        )
    assert result is not None
    assert result.status is TaskStatus.FAILED

    # 非终态任务仍可正常写回结果
    waiting_id = await _create_task(database, status=TaskStatus.WAITING_APPROVAL)
    async with database.session() as session:
        result = await apply_graph_result(
            session, task_id=waiting_id, result={"status": "succeeded", "final_answer": "ok"}
        )
    assert result is not None
    assert result.status is TaskStatus.SUCCEEDED
