"""资源管理工具：query_resource / check_quota / create_resource_request。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, cast

from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError
from sqlalchemy import Numeric, select
from sqlalchemy import cast as sa_cast

from app.core import clock
from app.db.models.enums import ProjectEnv, RequestType, ResourceStatus, ResourceType, UserRole
from app.db.models.resources import Resource
from app.db.repositories.projects import ProjectRepository
from app.db.repositories.resources import QuotaRepository, ResourceRepository
from app.mcp.schemas import (
    CheckQuotaInput,
    CreateResourceRequestInput,
    EnvName,
    QueryResourceInput,
    ResourceStatusName,
    ResourceTypeName,
)
from app.mcp.server.guard import (
    ToolContext,
    ToolFailure,
    ensure_request_payload_matches,
    execute,
    mark_request_executed,
    member_project_ids,
    require_approved_request,
    require_capability,
    require_member,
)
from app.schemas.request_payload import validate_payload
from app.services.quota_service import QuotaUsage, evaluate_request, list_quota_usage


def _serialize(resource: Resource) -> dict[str, Any]:
    return {
        "id": resource.id,
        "code": resource.code,
        "project_id": resource.project_id,
        "type": resource.type.value,
        "spec": dict(resource.spec),
        "status": resource.status.value,
    }


def _usage_of(usages: list[QuotaUsage], resource_type: ResourceType) -> QuotaUsage | None:
    for usage in usages:
        if usage.resource_type == resource_type:
            return usage
    return None


def _limits(usage: QuotaUsage) -> dict[str, Any]:
    return {
        "cpu": float(usage.cpu_limit),
        "memory_gb": float(usage.memory_limit_gb),
        "max_count": usage.max_count,
    }


def _used(usage: QuotaUsage) -> dict[str, Any]:
    return {
        "cpu": float(usage.used_cpu),
        "memory_gb": float(usage.used_memory_gb),
        "count": usage.used_count,
    }


def _remaining(usage: QuotaUsage) -> dict[str, Any]:
    return {
        "cpu": float(usage.remaining_cpu),
        "memory_gb": float(usage.remaining_memory_gb),
        "count": usage.remaining_count,
    }


def _ensure_zone_matches_env(env: str, zone: str | None) -> None:
    """MCP 侧独立校验：zone 必须属于 env 对应空间，不能只依赖 Agent/Pydantic。"""
    if zone is None:
        return
    expected_prefix = "prd-" if env == "prod" else "stg-"
    if not zone.startswith(expected_prefix):
        raise ToolFailure(
            "ZONE_ENV_MISMATCH",
            f"env={env} 时 zone 必须以 {expected_prefix} 开头，实际为 {zone}",
            details={"env": env, "zone": zone, "expected_prefix": expected_prefix},
        )


async def _query_resource(params: QueryResourceInput, ctx: ToolContext) -> dict[str, Any]:
    if params.project_id is not None:
        await require_member(ctx.session, project_id=params.project_id, actor_id=ctx.actor_id)
        project_ids = None
    else:
        # 不指定项目时只看"自己参与的项目 + 未分配的公共池"，
        # 避免任意用户借全局查询遍历其他项目的资源。
        project_ids = await member_project_ids(ctx.session, ctx.actor_id)
    rows, total = await ResourceRepository(ctx.session).list(
        project_id=params.project_id,
        project_ids=project_ids,
        include_unassigned=True,
        resource_type=ResourceType(params.resource_type) if params.resource_type else None,
        status=ResourceStatus(params.status) if params.status else None,
        min_cpu=params.min_cpu,
        min_memory_gb=params.min_memory_gb,
        limit=params.limit,
    )
    return {"items": [_serialize(row) for row in rows], "total": total}


async def _check_quota(params: CheckQuotaInput, ctx: ToolContext) -> dict[str, Any]:
    await require_member(ctx.session, project_id=params.project_id, actor_id=ctx.actor_id)
    usage = _usage_of(
        await list_quota_usage(ctx.session, params.project_id),
        ResourceType(params.resource_type),
    )
    if usage is None:
        raise ToolFailure("NOT_FOUND", f"项目 {params.project_id} 未配置该资源类型配额")
    count = params.requested_count if params.requested_count is not None else 1
    # 与 create_resource_request 口径一致：整单占用 = 单机规格 × 数量
    fits, violations = evaluate_request(
        usage,
        cpu=Decimal(str(params.requested_cpu or 0)) * count,
        memory_gb=Decimal(str(params.requested_memory_gb or 0)) * count,
        count=count,
    )
    return {
        "project_id": params.project_id,
        "resource_type": params.resource_type,
        "limit": _limits(usage),
        "used": _used(usage),
        "remaining": _remaining(usage),
        "fits": fits,
        "violations": violations,
    }


async def _create_resource_request(
    params: CreateResourceRequestInput, ctx: ToolContext
) -> dict[str, Any]:
    role = await require_capability(
        ctx.session, project_id=params.project_id, actor_id=ctx.actor_id, code="resource.request"
    )
    # 独立核验申请单：未审批、类型/项目/申请人不符、换幂等键重复执行都在此拒绝
    request = await require_approved_request(
        ctx.session,
        request_id=params.request_id,
        actor_id=ctx.actor_id,
        project_id=params.project_id,
        request_type=RequestType.RESOURCE,
    )
    _ensure_zone_matches_env(params.env, params.zone)
    try:
        approved = validate_payload("resource", request.payload)
    except ValidationError as exc:
        raise ToolFailure(
            "REQUEST_PAYLOAD_MISMATCH",
            f"申请单 {request.request_no} 的 payload 非法，拒绝执行",
            details={"request_id": request.id},
        ) from exc
    requested = validate_payload(
        "resource",
        {
            "resource_type": params.resource_type,
            "cpu": params.cpu,
            "memory_gb": params.memory_gb,
            "disk_gb": params.disk_gb,
            "count": params.count,
            "env": params.env,
            "zone": params.zone,
        },
    )
    ensure_request_payload_matches(request, requested, approved=approved)

    project = await ProjectRepository(ctx.session).get(params.project_id)
    if project is None:
        raise ToolFailure("NOT_FOUND", f"项目 {params.project_id} 不存在")

    if params.env == ProjectEnv.PROD.value and role not in (UserRole.OWNER, UserRole.MAINTAINER):
        raise ToolFailure(
            "PERMISSION_DENIED",
            "生产环境资源仅 owner/maintainer 可申请",
            details={"role": role.value},
        )
    if project.env == ProjectEnv.STAGING and params.env == ProjectEnv.PROD.value:
        raise ToolFailure(
            "PROJECT_ENV_MISMATCH",
            f"项目 {project.code} 为 staging 环境，不能申请生产资源",
            details={"project_env": project.env.value, "requested_env": params.env},
        )

    resource_type = ResourceType(params.resource_type)
    # 配额行锁：保证"统计 → 判定 → 选资源"在同一事务内串行，避免并发超卖。
    # 锁顺序：已审批申请单（前面已校验）→ 配额行 → 资源行。
    quota = await QuotaRepository(ctx.session).get_for_update(
        params.project_id, resource_type
    )
    if quota is None:
        raise ToolFailure("NOT_FOUND", f"项目 {project.code} 未配置 {params.resource_type} 配额")
    usage = _usage_of(await list_quota_usage(ctx.session, params.project_id), resource_type)
    if usage is None:
        raise ToolFailure("NOT_FOUND", f"项目 {project.code} 未配置 {params.resource_type} 配额")

    fits, violations = evaluate_request(
        usage,
        cpu=Decimal(str(params.cpu)) * params.count,
        memory_gb=Decimal(str(params.memory_gb)) * params.count,
        count=params.count,
    )
    if not fits:
        raise ToolFailure(
            "QUOTA_EXCEEDED",
            f"项目 {project.code} 配额不足：{', '.join(violations)}",
            details={
                "violations": violations,
                "limit": _limits(usage),
                "used": _used(usage),
                "remaining": _remaining(usage),
            },
        )

    spec = cast(Any, Resource.spec)
    zone_prefix = "prd" if params.env == ProjectEnv.PROD.value else "stg"
    conditions = [
        Resource.type == resource_type,
        Resource.status == ResourceStatus.AVAILABLE,
        sa_cast(spec["cpu"].astext, Numeric(10, 2)) >= Decimal(str(params.cpu)),
        sa_cast(spec["memory_gb"].astext, Numeric(10, 2))
        >= Decimal(str(params.memory_gb)),
        sa_cast(spec["disk_gb"].astext, Numeric(10, 2))
        >= Decimal(str(params.disk_gb)),
    ]
    # 始终限制在 env 对应的 stg/prd 空间内；zone 非空时再精确匹配
    conditions.append(spec["zone"].astext.like(f"{zone_prefix}%"))
    if params.zone:
        conditions.append(spec["zone"].astext == params.zone)
    stmt = (
        select(Resource)
        .where(*conditions)
        .order_by(Resource.id)
        .limit(params.count)
        .with_for_update()
    )
    picked = list((await ctx.session.scalars(stmt)).all())
    if len(picked) < params.count:
        raise ToolFailure(
            "NO_RESOURCE_AVAILABLE",
            f"可用 {params.resource_type} 资源不足，需要 {params.count} 台",
            details={"requested": params.count, "available": len(picked)},
        )

    for resource in picked:
        resource.status = ResourceStatus.ALLOCATED
        resource.project_id = params.project_id
    mark_request_executed(request, clock.now())
    await ctx.session.flush()

    return {
        "request_id": request.id,
        "resource_ids": [resource.id for resource in picked],
        "codes": [resource.code for resource in picked],
        "project_id": params.project_id,
        "allocated_at": clock.now().isoformat(),
    }


def register(server: FastMCP) -> None:
    @server.tool(
        name="query_resource",
        description="查询资源实例（只读）。不传 project_id 时查询全局资源池。",
    )
    async def query_resource(
        actor: int,
        actor_token: str,
        project_id: int | None = None,
        resource_type: ResourceTypeName | None = None,
        status: ResourceStatusName | None = None,
        min_cpu: float | None = None,
        min_memory_gb: float | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await execute(
            "query_resource",
            QueryResourceInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "project_id": project_id,
                "resource_type": resource_type,
                "status": status,
                "min_cpu": min_cpu,
                "min_memory_gb": min_memory_gb,
                "limit": limit,
            },
            _query_resource,
            write=False,
            actor=actor,
        )

    @server.tool(
        name="check_quota",
        description="查询项目配额、实时用量与余量，并给出能否满足本次请求的确定性结论（只读）。",
    )
    async def check_quota(
        actor: int,
        actor_token: str,
        project_id: int,
        resource_type: ResourceTypeName,
        requested_cpu: float | None = None,
        requested_memory_gb: float | None = None,
        requested_count: int | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "check_quota",
            CheckQuotaInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "project_id": project_id,
                "resource_type": resource_type,
                "requested_cpu": requested_cpu,
                "requested_memory_gb": requested_memory_gb,
                "requested_count": requested_count,
            },
            _check_quota,
            write=False,
            actor=actor,
        )

    @server.tool(
        name="create_resource_request",
        description="执行已审批通过的资源申请并分配资源（写操作，需幂等键与 request_id）。",
    )
    async def create_resource_request(
        actor: int,
        actor_token: str,
        request_id: int,
        project_id: int,
        resource_type: ResourceTypeName,
        cpu: float,
        memory_gb: float,
        env: EnvName,
        idempotency_key: str,
        disk_gb: float = 100,
        count: int = 1,
        zone: str | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "create_resource_request",
            CreateResourceRequestInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "request_id": request_id,
                "project_id": project_id,
                "resource_type": resource_type,
                "cpu": cpu,
                "memory_gb": memory_gb,
                "disk_gb": disk_gb,
                "count": count,
                "env": env,
                "zone": zone,
                "idempotency_key": idempotency_key,
            },
            _create_resource_request,
            write=True,
            actor=actor,
        )
