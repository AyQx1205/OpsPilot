"""权限管理工具：query_project_members / check_permission / grant_permission。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError
from sqlalchemy import func, select

from app.core import clock
from app.db.models.access import Permission
from app.db.models.enums import PermissionStatus, RequestType
from app.db.repositories.permissions import PermissionRepository
from app.db.repositories.projects import MemberRepository
from app.db.repositories.users import UserRepository
from app.mcp.schemas import (
    CheckPermissionInput,
    GrantPermissionInput,
    QueryProjectMembersInput,
    RoleName,
)
from app.mcp.server.guard import (
    ToolContext,
    ToolFailure,
    ensure_no_escalation,
    ensure_request_payload_matches,
    execute,
    mark_request_executed,
    require_approved_request,
    require_capability,
    require_member,
)
from app.schemas.request_payload import validate_payload
from app.services.permission_service import is_grant_active

MAX_MEMBERS = 100


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _query_project_members(
    params: QueryProjectMembersInput, ctx: ToolContext
) -> dict[str, Any]:
    await require_member(ctx.session, project_id=params.project_id, actor_id=ctx.actor_id)
    rows, _ = await MemberRepository(ctx.session).list_by_project(
        params.project_id, limit=MAX_MEMBERS
    )
    users = await UserRepository(ctx.session).get_many([row.user_id for row in rows])
    items: list[dict[str, Any]] = []
    for row in rows:
        if params.role is not None and row.role.value != params.role:
            continue
        user = users.get(row.user_id)
        items.append(
            {
                "user_id": row.user_id,
                "username": user.username if user is not None else None,
                "role": row.role.value,
                "joined_at": _iso(row.joined_at),
            }
        )
    return {"items": items, "total": len(items)}


async def _check_permission(params: CheckPermissionInput, ctx: ToolContext) -> dict[str, Any]:
    await require_member(ctx.session, project_id=params.project_id, actor_id=ctx.actor_id)
    repository = PermissionRepository(ctx.session)
    now = clock.now()
    grants: list[dict[str, Any]] = []
    for code in params.permission_codes:
        grant = await repository.get_active(
            params.project_id, params.user_id, code, now=now
        )
        grants.append(
            {
                "code": code,
                "granted": grant is not None,
                "expires_at": _iso(grant.expires_at) if grant is not None else None,
                "source": "permission" if grant is not None else "none",
            }
        )
    return {
        "user_id": params.user_id,
        "grants": grants,
        "all_granted": all(item["granted"] for item in grants),
    }


async def _grant_permission(params: GrantPermissionInput, ctx: ToolContext) -> dict[str, Any]:
    role = await require_capability(
        ctx.session, project_id=params.project_id, actor_id=ctx.actor_id, code="perm.grant"
    )
    ensure_no_escalation(role, params.codes)

    # 独立核验申请单：未审批、类型/项目/申请人不符、换幂等键重复执行都在此拒绝
    request = await require_approved_request(
        ctx.session,
        request_id=params.request_id,
        actor_id=ctx.actor_id,
        project_id=params.project_id,
        request_type=RequestType.PERMISSION,
    )

    target = await UserRepository(ctx.session).get(params.user_id)
    if target is None or not target.is_active:
        raise ToolFailure("INVALID_TARGET_USER", f"目标用户 {params.user_id} 不存在或已停用")
    member = await MemberRepository(ctx.session).get(params.project_id, params.user_id)
    if member is None:
        raise ToolFailure(
            "INVALID_TARGET_USER",
            f"用户 {params.user_id} 不是项目 {params.project_id} 的成员，不能授权",
        )

    try:
        approved = validate_payload("permission", request.payload)
    except ValidationError as exc:
        raise ToolFailure(
            "REQUEST_PAYLOAD_MISMATCH",
            f"申请单 {request.request_no} 的 payload 非法，拒绝执行",
            details={"request_id": request.id},
        ) from exc
    approved_expires: Any = approved.get("expires_at")
    if isinstance(approved_expires, str):
        try:
            approved_expires = datetime.fromisoformat(approved_expires)
        except ValueError:
            # 保留原始字符串，后续比较必然与 datetime/None 不一致，按篡改拒绝
            approved_expires = approved.get("expires_at")
    ensure_request_payload_matches(
        request,
        {
            "target_user": target.username,
            "codes": sorted({str(code) for code in params.codes}),
            "expires_at": params.expires_at,
        },
        payload={
            **approved,
            "codes": sorted({str(code) for code in approved.get("codes") or []}),
            "expires_at": approved_expires,
        },
    )

    now = clock.now()
    if params.expires_at is not None and params.expires_at <= now:
        raise ToolFailure("INVALID_ARGUMENT", "expires_at 必须晚于当前时间")

    # 同一目标的授权串行化，避免并发插入撞活跃唯一约束
    await ctx.session.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtext(f"permission:{params.project_id}:{params.user_id}")
            )
        )
    )

    granted: list[dict[str, Any]] = []
    skipped: list[str] = []
    for code in params.codes:
        existing = await ctx.session.scalar(
            select(Permission)
            .where(
                Permission.project_id == params.project_id,
                Permission.user_id == params.user_id,
                Permission.permission_code == code,
            )
            .order_by(Permission.id.desc())
            .limit(1)
        )
        if existing is not None and is_grant_active(
            status=existing.status, expires_at=existing.expires_at, now=now
        ):
            skipped.append(code)
            continue
        if existing is None:
            existing = Permission(
                project_id=params.project_id,
                user_id=params.user_id,
                permission_code=code,
            )
            ctx.session.add(existing)
        existing.status = PermissionStatus.ACTIVE
        existing.expires_at = params.expires_at
        existing.granted_by = ctx.actor_id
        existing.granted_at = now
        granted.append(
            {
                "code": code,
                "expires_at": _iso(params.expires_at),
                "status": PermissionStatus.ACTIVE.value,
            }
        )

    mark_request_executed(request, clock.now())
    await ctx.session.flush()
    return {
        "request_id": request.id,
        "user_id": params.user_id,
        "granted": granted,
        "skipped": skipped,
    }


def register(server: FastMCP) -> None:
    @server.tool(
        name="query_project_members",
        description="查询项目成员及其角色（只读）。",
    )
    async def query_project_members(
        actor: int,
        actor_token: str,
        project_id: int,
        role: RoleName | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "query_project_members",
            QueryProjectMembersInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "project_id": project_id,
                "role": role,
            },
            _query_project_members,
            write=False,
            actor=actor,
        )

    @server.tool(
        name="check_permission",
        description="查询目标用户在项目内是否已具备指定权限码（只读，用于避免重复授予）。",
    )
    async def check_permission(
        actor: int,
        actor_token: str,
        project_id: int,
        user_id: int,
        permission_codes: list[str],
    ) -> dict[str, Any]:
        return await execute(
            "check_permission",
            CheckPermissionInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "project_id": project_id,
                "user_id": user_id,
                "permission_codes": permission_codes,
            },
            _check_permission,
            write=False,
            actor=actor,
        )

    @server.tool(
        name="grant_permission",
        description="执行已审批通过的权限申请并为项目成员授予权限码（写操作，需幂等键与 request_id）。",
    )
    async def grant_permission(
        actor: int,
        actor_token: str,
        request_id: int,
        project_id: int,
        user_id: int,
        codes: list[str],
        idempotency_key: str,
        expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        return await execute(
            "grant_permission",
            GrantPermissionInput,
            {
                "actor": actor,
                "actor_token": actor_token,
                "request_id": request_id,
                "project_id": project_id,
                "user_id": user_id,
                "codes": codes,
                "expires_at": expires_at,
                "idempotency_key": idempotency_key,
            },
            _grant_permission,
            write=True,
            actor=actor,
        )
