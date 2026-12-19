"""部署管理工具：query_deployment / create_change_request / trigger_deploy。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import get_settings
from app.core.ids import new_request_no, payload_hash
from app.db.models.access import Deployment
from app.db.models.enums import (
    ApprovalStatus,
    DeploymentStatus,
    ProjectEnv,
    RequestStatus,
    RequestType,
    UserRole,
)
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.repositories.deployments import DeploymentRepository
from app.db.repositories.projects import ProjectRepository
from app.db.repositories.workflow import OpRequestRepository
from app.mcp.schemas import (
    CreateChangeRequestInput,
    EnvName,
    QueryDeploymentInput,
    TriggerDeployInput,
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
from app.schemas.request_payload import DeployPayload, validate_payload

PROD_RISK = 3
STAGING_RISK = 2


def _serialize(deployment: Deployment) -> dict[str, Any]:
    return {
        "id": deployment.id,
        "project_id": deployment.project_id,
        "service_name": deployment.service_name,
        "env": deployment.env.value,
        "current_version": deployment.current_version,
        "available_versions": list(deployment.available_versions),
        "status": deployment.status.value,
        "last_deployed_at": (
            deployment.last_deployed_at.isoformat() if deployment.last_deployed_at else None
        ),
    }


async def _query_deployment(params: QueryDeploymentInput, ctx: ToolContext) -> dict[str, Any]:
    if params.project_id is not None:
        await require_member(ctx.session, project_id=params.project_id, actor_id=ctx.actor_id)
        project_ids = [params.project_id]
    else:
        project_ids = await member_project_ids(ctx.session, ctx.actor_id)
        if not project_ids:
            return {"items": [], "total": 0}

    rows, total = await DeploymentRepository(ctx.session).list(
        project_ids=project_ids,
        service_name=params.service_name,
        env=ProjectEnv(params.env) if params.env else None,
        limit=50,
    )
    return {"items": [_serialize(row) for row in rows], "total": total}


async def _next_change_no(session: AsyncSession, now: datetime) -> str:
    """按天分配变更单号；咨询锁 + 最大序号，删除历史行后也不会撞唯一约束。"""
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext("op_requests:change_no"))))
    prefix = f"CHG-{now:%Y%m%d}-"
    numbers = await session.scalars(
        select(OpRequest.request_no).where(OpRequest.request_no.like(f"{prefix}%"))
    )
    max_seq = 0
    for request_no in numbers:
        suffix = str(request_no).rsplit("-", 1)[-1]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return new_request_no(now, max_seq + 1, prefix="CHG")


def _change_result(
    change: OpRequest, *, task: Task, deduplicated: bool
) -> dict[str, Any]:
    """统一的变更单返回结构；重复请求返回已有记录与真实状态。"""
    return {
        "change_id": change.id,
        "request_no": change.request_no,
        "status": change.status.value if deduplicated else "registered",
        "risk_hint": change.risk_level,
        "task_id": str(change.task_id),
        "task_status": task.status.value,
        "deduplicated": deduplicated,
    }


async def _create_change_request(
    params: CreateChangeRequestInput, ctx: ToolContext
) -> dict[str, Any]:
    await require_capability(
        ctx.session, project_id=params.project_id, actor_id=ctx.actor_id, code="deploy.request"
    )
    project = await ProjectRepository(ctx.session).get(params.project_id)
    if project is None:
        raise ToolFailure("NOT_FOUND", f"项目 {params.project_id} 不存在")
    if project.env.value != params.env:
        raise ToolFailure(
            "PROJECT_ENV_MISMATCH",
            f"项目 {project.code} 的环境是 {project.env.value}，与请求的 {params.env} 不一致",
            details={"project_env": project.env.value, "requested_env": params.env},
        )

    try:
        task_uuid = uuid.UUID(params.task_id)
    except ValueError as exc:
        raise ToolFailure("INVALID_ARGUMENT", f"task_id 不是合法 UUID：{params.task_id}") from exc
    task = await ctx.session.get(Task, task_uuid)
    if task is None:
        raise ToolFailure("NOT_FOUND", f"任务 {params.task_id} 不存在")
    if task.user_id != ctx.actor_id:
        raise ToolFailure("PERMISSION_DENIED", "只能为自己名下的任务登记变更单")
    if task.project_id != params.project_id:
        raise ToolFailure(
            "PERMISSION_DENIED",
            "任务与变更单的项目不一致，拒绝登记",
            details={"task_project_id": task.project_id, "project_id": params.project_id},
        )

    # 业务内容先归一化再哈希：只有影响实际部署的字段参与指纹，
    # reason 属于非业务元数据，不参与去重判断
    payload = DeployPayload(
        service_name=params.service_name,
        env=params.env,
        version=params.version,
        rollback_version=params.rollback_version,
    ).model_dump(mode="json")
    fingerprint = payload_hash(payload)
    repository = OpRequestRepository(ctx.session)
    existing = await repository.find_same(
        task_id=task_uuid,
        request_type=RequestType.DEPLOY,
        payload_hash=fingerprint,
    )
    if existing is not None:
        return _change_result(existing, task=task, deduplicated=True)

    deployment = await DeploymentRepository(ctx.session).get(
        params.project_id, params.service_name, ProjectEnv(params.env)
    )
    if deployment is None:
        raise ToolFailure(
            "NOT_FOUND",
            f"项目 {project.code} 的 {params.service_name}/{params.env} 尚未登记部署记录",
        )
    if params.version not in list(deployment.available_versions):
        raise ToolFailure(
            "VERSION_NOT_BUILDABLE",
            f"版本 {params.version} 不在 {params.service_name} 的可部署清单中",
            details={"available_versions": list(deployment.available_versions)},
        )
    if params.env == ProjectEnv.PROD.value and not params.rollback_version:
        raise ToolFailure("ROLLBACK_REQUIRED", "生产变更必须提供回滚版本")

    risk = PROD_RISK if params.env == ProjectEnv.PROD.value else STAGING_RISK
    now = clock.now()
    request_no = await _next_change_no(ctx.session, now)
    change = OpRequest(
        request_no=request_no,
        task_id=task_uuid,
        type=RequestType.DEPLOY,
        project_id=params.project_id,
        applicant_id=ctx.actor_id,
        payload=payload,
        payload_hash=fingerprint,
        status=RequestStatus.PENDING_APPROVAL,
        risk_level=risk,
        approval_required=True,
        policy_report={
            "decision": "need_approval",
            "risk_level": risk,
            "source": "mcp.create_change_request",
            "reason": params.reason,
        },
        version=0,
    )
    try:
        # SAVEPOINT + 唯一索引：并发同 payload 只有一个事务能插入成功
        async with ctx.session.begin_nested():
            ctx.session.add(change)
            await ctx.session.flush()
    except IntegrityError:
        existing = await repository.find_same(
            task_id=task_uuid,
            request_type=RequestType.DEPLOY,
            payload_hash=fingerprint,
        )
        if existing is None:
            raise
        return _change_result(existing, task=task, deduplicated=True)

    # 变更单必须同步生成待审批单，否则任务会永久停在 pending_approval
    settings = get_settings()
    ctx.session.add(
        Approval(
            request_id=change.id,
            task_id=task_uuid,
            status=ApprovalStatus.PENDING,
            required_role=(
                UserRole.OWNER if risk >= PROD_RISK else UserRole.MAINTAINER
            ),
            expires_at=now + timedelta(hours=settings.approval_ttl_hours),
        )
    )
    await ctx.session.flush()
    return _change_result(change, task=task, deduplicated=False)


async def _trigger_deploy(params: TriggerDeployInput, ctx: ToolContext) -> dict[str, Any]:
    await require_capability(
        ctx.session, project_id=params.project_id, actor_id=ctx.actor_id, code="deploy.trigger"
    )

    # 行锁 + 独立复核申请单与审批记录：未审批、类型/项目/申请人不符都拒绝，
    # 同时串行化同一变更单的并发触发，避免换幂等键重复部署
    change = await require_approved_request(
        ctx.session,
        request_id=params.change_id,
        actor_id=ctx.actor_id,
        project_id=params.project_id,
        request_type=RequestType.DEPLOY,
        not_approved_code="CHANGE_NOT_APPROVED",
    )

    # 部署入参必须与已审批变更单的完整 payload 一致（含 rollback_version），
    # 防止"审批 A、执行 B"或遗漏生产回滚版本
    approved = validate_payload("deploy", change.payload)
    requested = validate_payload(
        "deploy",
        {
            "service_name": params.service_name,
            "env": params.env,
            "version": params.version,
            "rollback_version": params.rollback_version,
        },
    )
    ensure_request_payload_matches(
        change,
        requested,
        approved=approved,
        error_code="CHANGE_PAYLOAD_MISMATCH",
    )

    # 同一服务的部署记录也要加锁，避免不同变更单并发覆盖 current_version
    deployment = await ctx.session.scalar(
        select(Deployment)
        .where(
            Deployment.project_id == params.project_id,
            Deployment.service_name == params.service_name,
            Deployment.env == ProjectEnv(params.env),
        )
        .with_for_update()
    )
    if deployment is None:
        raise ToolFailure("NOT_FOUND", f"部署记录 {params.service_name}/{params.env} 不存在")
    if deployment.status == DeploymentStatus.DEPLOYING:
        raise ToolFailure("DEPLOY_IN_PROGRESS", f"{params.service_name} 正在部署中，请稍后再试")
    if params.version not in list(deployment.available_versions):
        raise ToolFailure(
            "VERSION_NOT_AVAILABLE",
            f"版本 {params.version} 不在可部署清单中",
            details={"available_versions": list(deployment.available_versions)},
        )

    now = clock.now()
    previous_version = deployment.current_version
    deployment.current_version = params.version
    deployment.status = DeploymentStatus.SUCCESS
    deployment.last_deployed_at = now
    deployment.last_change_request_id = change.id
    mark_request_executed(change, now)

    return {
        "deployment_id": deployment.id,
        "change_id": change.id,
        "status": DeploymentStatus.SUCCESS.value,
        "accepted_version": params.version,
        "accepted_rollback_version": params.rollback_version,
        "previous_version": previous_version,
    }


def register(server: FastMCP) -> None:
    @server.tool(
        name="query_deployment",
        description="查询服务部署状态与可部署版本清单（只读）。",
    )
    async def query_deployment(
        actor: int,
        actor_token: str,
        project_id: int | None = None,
        service_name: str | None = None,
        env: EnvName | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "query_deployment",
            QueryDeploymentInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "project_id": project_id,
                "service_name": service_name,
                "env": env,
            },
            _query_deployment,
            write=False,
            actor=actor,
        )

    @server.tool(
        name="create_change_request",
        description="登记变更单（写操作，需幂等键）：只登记不部署，等待人工审批。",
    )
    async def create_change_request(
        actor: int,
        actor_token: str,
        task_id: str,
        project_id: int,
        service_name: str,
        env: EnvName,
        version: str,
        reason: str,
        idempotency_key: str,
        rollback_version: str | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "create_change_request",
            CreateChangeRequestInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "task_id": task_id,
                "project_id": project_id,
                "service_name": service_name,
                "env": env,
                "version": version,
                "rollback_version": rollback_version,
                "reason": reason,
                "idempotency_key": idempotency_key,
            },
            _create_change_request,
            write=True,
            actor=actor,
        )

    @server.tool(
        name="trigger_deploy",
        description="执行部署（写操作，需幂等键）；change_id 必须已审批通过，否则拒绝。",
    )
    async def trigger_deploy(
        actor: int,
        actor_token: str,
        project_id: int,
        service_name: str,
        env: EnvName,
        version: str,
        change_id: int,
        idempotency_key: str,
        rollback_version: str | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "trigger_deploy",
            TriggerDeployInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "project_id": project_id,
                "service_name": service_name,
                "env": env,
                "version": version,
                "rollback_version": rollback_version,
                "change_id": change_id,
                "idempotency_key": idempotency_key,
            },
            _trigger_deploy,
            write=True,
            actor=actor,
        )
