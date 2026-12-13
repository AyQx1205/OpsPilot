"""任务接口：提交需求、查询状态、补充参数、查询申请与执行记录。

触发方式由 `TASK_TRIGGER` 决定（inline → BackgroundTasks，celery → worker），
响应返回时工作流可能仍在运行，前端通过 `GET /tasks/{id}` 轮询状态。
`POST /tasks` 的 `client_request_id` 走 Redis 幂等键 + 数据库唯一约束双重去重。
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_app_settings,
    get_redis_client,
    get_session,
    pagination,
    require_user,
)
from app.core.config import Settings
from app.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.core.redis import RedisClient
from app.db.models.enums import TaskStatus
from app.db.models.users import User
from app.db.models.workflow import Task
from app.db.repositories.projects import MemberRepository, ProjectRepository
from app.db.repositories.workflow import (
    ExecutionRepository,
    OpRequestRepository,
    TaskRepository,
)
from app.mcp.server.guard import member_project_ids
from app.schemas.common import Page, PageParams
from app.schemas.workflow import (
    ClarifyRequest,
    ExecutionRead,
    OpRequestRead,
    TaskCreateRequest,
    TaskRead,
)
from app.services import idempotency_service
from app.services.task_dispatch import enqueue_clarify, enqueue_run, mark_task_failed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["workflow"], dependencies=[Depends(require_user)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
RedisDep = Annotated[RedisClient, Depends(get_redis_client)]
PageDep = Annotated[PageParams, Depends(pagination)]
UserDep = Annotated[User, Depends(require_user)]


def _ensure_task_owner(task: Task, user: User) -> None:
    """幂等命中必须校验归属：不得用他人的 client_request_id 读取任务。"""
    if task.user_id != user.id:
        raise ConflictError(
            "该 client_request_id 已被其他用户使用",
            code="CLIENT_REQUEST_ID_CONFLICT",
        )


@router.post(
    "/tasks",
    response_model=TaskRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="提交运维需求并异步启动工作流",
)
async def create_task(
    payload: TaskCreateRequest,
    background: BackgroundTasks,
    session: SessionDep,
    settings: SettingsDep,
    redis: RedisDep,
    user: UserDep,
) -> TaskRead:
    repository = TaskRepository(session)

    if payload.client_request_id:
        # 快路径：Redis 幂等键
        cached_task_id = await idempotency_service.lookup_task_id(
            redis, payload.client_request_id
        )
        if cached_task_id:
            cached = await repository.get(uuid.UUID(cached_task_id))
            if cached is not None:
                _ensure_task_owner(cached, user)
                return TaskRead.model_validate(cached)
        existing = await repository.get_by_client_request_id(payload.client_request_id)
        if existing is not None:
            _ensure_task_owner(existing, user)
            await idempotency_service.remember(
                redis,
                payload.client_request_id,
                str(existing.id),
                ttl_seconds=settings.idempotency_ttl_seconds,
            )
            return TaskRead.model_validate(existing)

    if payload.project_id is not None:
        if await ProjectRepository(session).get(payload.project_id) is None:
            raise NotFoundError(f"项目 {payload.project_id} 不存在")
        # 只允许项目成员提交任务，避免在他人项目下产生申请与副作用
        if await MemberRepository(session).role_of(payload.project_id, user.id) is None:
            raise ForbiddenError(
                f"用户 {user.id} 不是项目 {payload.project_id} 的成员",
                code="PROJECT_FORBIDDEN",
            )

    task = Task(
        id=uuid.uuid4(),
        client_request_id=payload.client_request_id,
        user_id=user.id,
        project_id=payload.project_id,
        input_text=payload.input_text,
        status=TaskStatus.QUEUED,
    )
    session.add(task)
    try:
        await session.commit()
    except IntegrityError:
        # 并发提交同一 client_request_id：数据库唯一约束兜底
        await session.rollback()
        existing = await repository.get_by_client_request_id(payload.client_request_id or "")
        if existing is None:
            raise
        _ensure_task_owner(existing, user)
        await idempotency_service.remember(
            redis,
            payload.client_request_id or "",
            str(existing.id),
            ttl_seconds=settings.idempotency_ttl_seconds,
        )
        return TaskRead.model_validate(existing)

    if payload.client_request_id:
        await idempotency_service.remember(
            redis,
            payload.client_request_id,
            str(task.id),
            ttl_seconds=settings.idempotency_ttl_seconds,
        )

    try:
        trigger = enqueue_run(str(task.id), settings, background)
    except ServiceUnavailableError:
        # 投递失败时把任务落为 failed，避免"接口 503 但任务永远 queued"
        await mark_task_failed(
            settings, str(task.id), "BROKER_UNAVAILABLE", "任务未投递到 worker"
        )
        logger.error(
            "api.task_enqueue_failed",
            extra={"event": "task", "task_id": str(task.id)},
        )
        raise
    logger.info(
        "api.task_created",
        extra={
            "event": "task",
            "task_id": str(task.id),
            "status": task.status.value,
            "tool": trigger,
        },
    )
    return TaskRead.model_validate(task)


@router.get("/tasks/{task_id}", response_model=TaskRead, summary="查询任务状态")
async def get_task(task_id: uuid.UUID, session: SessionDep, user: UserDep) -> TaskRead:
    task = await TaskRepository(session).get(task_id)
    if task is None:
        raise NotFoundError(f"任务 {task_id} 不存在")
    if task.user_id != user.id:
        member_projects = set(await member_project_ids(session, user.id))
        if task.project_id not in member_projects:
            raise NotFoundError(f"任务 {task_id} 不存在")
    return TaskRead.model_validate(task)


@router.post(
    "/tasks/{task_id}/clarify",
    response_model=TaskRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="补充参数并恢复工作流",
)
async def clarify_task(
    task_id: uuid.UUID,
    payload: ClarifyRequest,
    background: BackgroundTasks,
    session: SessionDep,
    settings: SettingsDep,
    user: UserDep,
) -> TaskRead:
    task = await TaskRepository(session).get(task_id)
    if task is None or task.user_id != user.id:
        raise NotFoundError(f"任务 {task_id} 不存在")
    if task.status != TaskStatus.WAITING_INPUT:
        raise ConflictError(
            f"任务 {task_id} 当前状态为 {task.status.value}，不能补充参数",
            code="TASK_NOT_RESUMABLE",
            details={"status": task.status.value},
        )
    try:
        enqueue_clarify(str(task.id), payload.values, settings, background)
    except ServiceUnavailableError:
        await mark_task_failed(
            settings, str(task.id), "BROKER_UNAVAILABLE", "补充参数未投递到 worker"
        )
        raise
    return TaskRead.model_validate(task)


@router.get(
    "/tasks/{task_id}/requests",
    response_model=Page[OpRequestRead],
    summary="查询任务产生的申请单",
)
async def list_task_requests(
    task_id: uuid.UUID,
    session: SessionDep,
    page: PageDep,
    user: UserDep,
) -> Page[OpRequestRead]:
    task = await TaskRepository(session).get(task_id)
    if task is None or task.user_id != user.id:
        raise NotFoundError(f"任务 {task_id} 不存在")
    rows, total = await OpRequestRepository(session).list(
        task_id=task_id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[OpRequestRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/tasks/{task_id}/executions",
    response_model=Page[ExecutionRead],
    summary="查询任务的工具执行台账",
)
async def list_task_executions(
    task_id: uuid.UUID,
    session: SessionDep,
    page: PageDep,
    user: UserDep,
) -> Page[ExecutionRead]:
    task = await TaskRepository(session).get(task_id)
    if task is None or task.user_id != user.id:
        raise NotFoundError(f"任务 {task_id} 不存在")
    rows = list(await ExecutionRepository(session).list_by_task(task_id))
    window = rows[page.offset : page.offset + page.limit]
    return Page(
        items=[ExecutionRead.model_validate(row) for row in window],
        total=len(rows),
        limit=page.limit,
        offset=page.offset,
    )
