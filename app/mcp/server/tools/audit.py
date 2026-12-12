"""审计管理工具：query_operation_history。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import select

from app.db.models.audit import AuditLog
from app.db.models.workflow import Task
from app.db.repositories.base import fetch_page
from app.db.repositories.projects import MemberRepository
from app.mcp.schemas import QueryOperationHistoryInput
from app.mcp.server.guard import ToolContext, ToolFailure, execute


def _serialize(row: AuditLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "action": row.action,
        "actor_type": row.actor_type.value,
        "actor_id": row.actor_id,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "task_id": str(row.task_id) if row.task_id else None,
        "detail": dict(row.detail),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def _query_operation_history(
    params: QueryOperationHistoryInput, ctx: ToolContext
) -> dict[str, Any]:
    stmt = select(AuditLog).order_by(AuditLog.id.desc())

    if params.task_id is not None:
        try:
            task_uuid = uuid.UUID(params.task_id)
        except ValueError as exc:
            raise ToolFailure("INVALID_ARGUMENT", f"task_id 不是合法 UUID：{params.task_id}") from exc
        task = await ctx.session.get(Task, task_uuid)
        if task is None:
            raise ToolFailure("NOT_FOUND", f"任务 {params.task_id} 不存在")
        if task.user_id != ctx.actor_id and (
            task.project_id is None
            or await MemberRepository(ctx.session).get(task.project_id, ctx.actor_id) is None
        ):
            raise ToolFailure("PERMISSION_DENIED", "无权查看该任务的审计记录")
        stmt = stmt.where(AuditLog.task_id == task_uuid)
    elif params.project_id is not None:
        role = await MemberRepository(ctx.session).role_of(params.project_id, ctx.actor_id)
        if role is None:
            raise ToolFailure("PERMISSION_DENIED", f"用户 {ctx.actor_id} 不是项目 {params.project_id} 的成员")
        stmt = stmt.where(AuditLog.detail["project_id"].astext == str(params.project_id))
    else:
        stmt = stmt.where(AuditLog.actor_id == ctx.actor_id)

    if params.action is not None:
        stmt = stmt.where(AuditLog.action.in_([params.action, f"mcp.{params.action}"]))
    if params.created_from is not None:
        stmt = stmt.where(AuditLog.created_at >= params.created_from)
    if params.created_to is not None:
        stmt = stmt.where(AuditLog.created_at <= params.created_to)

    rows, total = await fetch_page(ctx.session, stmt, limit=params.limit, offset=0)
    return {"items": [_serialize(row) for row in rows], "total": total}


def register(server: FastMCP) -> None:
    @server.tool(
        name="query_operation_history",
        description="查询审计记录（只读）。按任务/项目/动作过滤，可见范围由服务端独立校验。",
    )
    async def query_operation_history(
        actor: int,
        task_id: str | None = None,
        project_id: int | None = None,
        action: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        return await execute(
            "query_operation_history",
            QueryOperationHistoryInput,
            {
                "actor": actor,
                "task_id": task_id,
                "project_id": project_id,
                "action": action,
                "created_from": created_from,
                "created_to": created_to,
                "limit": limit,
            },
            _query_operation_history,
            write=False,
            actor=actor,
        )
