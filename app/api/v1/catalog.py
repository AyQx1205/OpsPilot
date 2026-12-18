"""模拟业务系统的只读查询接口。

这些接口只做展示与人工核对，真正的准入判定在策略引擎中完成。所有查询都先经
`AuthorizationService` 收窄到调用人的可见范围，再用 SQL `IN` / join 过滤：

- 项目、成员、配额、权限、部署、资源只返回调用人参与的项目；
- 用户列表只包含本人与共享项目的成员，邮箱仅本人可见；
- 资源不带 project_id 时返回“成员项目 + 未分配公共池”，显式 project_id 必须可见；
- 对象详情不存在与无权访问返回相同 404。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_app_settings,
    get_redis_client,
    get_session,
    pagination,
    require_user,
)
from app.core import clock
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.redis import RedisClient
from app.db.models.enums import ProjectEnv, ResourceStatus, ResourceType
from app.db.models.users import User
from app.db.repositories.deployments import DeploymentRepository
from app.db.repositories.permissions import PermissionRepository
from app.db.repositories.projects import ProjectRepository
from app.db.repositories.resources import ResourceRepository
from app.db.repositories.users import UserRepository
from app.schemas.catalog import (
    DeploymentRead,
    MemberRead,
    PermissionRead,
    ProjectRead,
    QuotaRead,
    ResourceRead,
    UserRead,
)
from app.schemas.common import Page, PageParams
from app.services import cache_service
from app.services.authorization_service import AuthorizationService
from app.services.quota_service import list_quota_usage

router = APIRouter(tags=["catalog"], dependencies=[Depends(require_user)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
PageDep = Annotated[PageParams, Depends(pagination)]
RedisDep = Annotated[RedisClient, Depends(get_redis_client)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
UserDep = Annotated[User, Depends(require_user)]


@router.get("/users", response_model=Page[UserRead], summary="用户列表")
async def list_users(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    is_active: Annotated[bool | None, Query()] = None,
) -> Page[UserRead]:
    authorization = AuthorizationService(session)
    visible_ids = await authorization.visible_user_ids(user.id)
    rows, total = await UserRepository(session).list(
        is_active=is_active,
        user_ids=visible_ids,
        limit=page.limit,
        offset=page.offset,
    )
    items: list[UserRead] = []
    for row in rows:
        payload = UserRead.model_validate(row)
        # 邮箱只对本人可见；其余人一律置空
        if row.id != user.id:
            payload = payload.model_copy(update={"email": None})
        items.append(payload)
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/projects", response_model=Page[ProjectRead], summary="项目列表")
async def list_projects(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    env: Annotated[ProjectEnv | None, Query()] = None,
    owner_id: Annotated[int | None, Query(ge=1)] = None,
) -> Page[ProjectRead]:
    authorization = AuthorizationService(session)
    project_ids = await authorization.visible_project_ids(user.id)
    if not project_ids:
        return Page(items=[], total=0, limit=page.limit, offset=page.offset)
    rows, total = await ProjectRepository(session).list(
        env=env,
        owner_id=owner_id,
        project_ids=project_ids,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[ProjectRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/projects/{project_id}", response_model=ProjectRead, summary="项目详情")
async def get_project(
    project_id: int,
    session: SessionDep,
    user: UserDep,
    redis: RedisDep,
    settings: SettingsDep,
    response: Response,
) -> ProjectRead:
    # 先授权再读缓存：未授权请求不应命中或触达项目缓存
    await AuthorizationService(session).require_member(user.id, project_id)
    payload, cached = await cache_service.get_project(
        redis, session, project_id, ttl_seconds=settings.project_cache_ttl_seconds
    )
    if payload is None:
        raise NotFoundError(f"项目 {project_id} 不存在")
    response.headers["X-Cache"] = "hit" if cached else "miss"
    return ProjectRead.model_validate(payload)


@router.get(
    "/projects/{project_id}/members",
    response_model=Page[MemberRead],
    summary="项目成员",
)
async def list_members(
    project_id: int,
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    redis: RedisDep,
    settings: SettingsDep,
    response: Response,
) -> Page[MemberRead]:
    await AuthorizationService(session).require_member(user.id, project_id)
    project, project_cached = await cache_service.get_project(
        redis, session, project_id, ttl_seconds=settings.project_cache_ttl_seconds
    )
    if project is None:
        raise NotFoundError(f"项目 {project_id} 不存在")
    items, cached = await cache_service.get_members(
        redis, session, project_id, ttl_seconds=settings.member_cache_ttl_seconds
    )
    response.headers["X-Cache"] = "hit" if (project_cached and cached) else "miss"
    window = items[page.offset : page.offset + page.limit]
    return Page(
        items=[MemberRead.model_validate(item) for item in window],
        total=len(items),
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/projects/{project_id}/quotas",
    response_model=list[QuotaRead],
    summary="项目配额与实时用量",
)
async def list_project_quotas(
    project_id: int, session: SessionDep, user: UserDep
) -> list[QuotaRead]:
    authorization = AuthorizationService(session)
    await authorization.require_member(user.id, project_id)
    return [
        QuotaRead(
            resource_type=usage.resource_type,
            cpu_limit=float(usage.cpu_limit),
            memory_limit_gb=float(usage.memory_limit_gb),
            max_count=usage.max_count,
            used_cpu=float(usage.used_cpu),
            used_memory_gb=float(usage.used_memory_gb),
            used_count=usage.used_count,
            remaining_cpu=float(usage.remaining_cpu),
            remaining_memory_gb=float(usage.remaining_memory_gb),
            remaining_count=usage.remaining_count,
        )
        for usage in await list_quota_usage(session, project_id)
    ]


@router.get("/resources", response_model=Page[ResourceRead], summary="资源列表")
async def list_resources(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    project_id: Annotated[int | None, Query(ge=1)] = None,
    resource_type: Annotated[ResourceType | None, Query(alias="type")] = None,
    status: Annotated[ResourceStatus | None, Query()] = None,
) -> Page[ResourceRead]:
    authorization = AuthorizationService(session)
    if project_id is not None:
        # 显式项目必须可见，否则拒绝，避免用参数扩大可见范围
        await authorization.require_visible_project(user.id, project_id)
        rows, total = await ResourceRepository(session).list(
            project_id=project_id,
            resource_type=resource_type,
            status=status,
            limit=page.limit,
            offset=page.offset,
        )
    else:
        project_ids = await authorization.visible_project_ids(user.id)
        rows, total = await ResourceRepository(session).list(
            project_ids=project_ids,
            include_unassigned=True,
            resource_type=resource_type,
            status=status,
            limit=page.limit,
            offset=page.offset,
        )
    return Page(
        items=[ResourceRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/permissions", response_model=Page[PermissionRead], summary="权限授予列表")
async def list_permissions(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    project_id: Annotated[int | None, Query(ge=1)] = None,
    user_id: Annotated[int | None, Query(ge=1)] = None,
    active_only: Annotated[bool, Query()] = False,
) -> Page[PermissionRead]:
    authorization = AuthorizationService(session)
    now = clock.now() if active_only else None
    if project_id is not None:
        await authorization.require_visible_project(user.id, project_id)
        project_ids: list[int] | None = None
    else:
        project_ids = await authorization.visible_project_ids(user.id)
        if not project_ids:
            return Page(items=[], total=0, limit=page.limit, offset=page.offset)
    rows, total = await PermissionRepository(session).list(
        project_id=project_id,
        project_ids=project_ids,
        user_id=user_id,
        active_only=active_only,
        now=now,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[PermissionRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/deployments", response_model=Page[DeploymentRead], summary="部署记录")
async def list_deployments(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    project_id: Annotated[int | None, Query(ge=1)] = None,
    service_name: Annotated[str | None, Query(max_length=64)] = None,
    env: Annotated[ProjectEnv | None, Query()] = None,
) -> Page[DeploymentRead]:
    authorization = AuthorizationService(session)
    if project_id is not None:
        await authorization.require_visible_project(user.id, project_id)
        project_ids: list[int] | None = None
    else:
        project_ids = await authorization.visible_project_ids(user.id)
        if not project_ids:
            return Page(items=[], total=0, limit=page.limit, offset=page.offset)
    rows, total = await DeploymentRepository(session).list(
        project_id=project_id,
        project_ids=project_ids,
        service_name=service_name,
        env=env,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[DeploymentRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )
