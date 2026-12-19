"""MCP 工具守卫：参数校验 → 身份与越权校验 → 幂等 → 审计 → 异常包装。

设计要点：
1. **不信任主应用传入的 actor/project_id**：actor 必须存在于 users 且启用，
   且必须是目标项目成员；权限码能力由服务端角色表独立判定。
2. **幂等台账复用 `audit_logs`**：写工具成功后在同事务内追加一条
   `action="mcp.<tool>"`、`detail.idempotency_key=<key>`、`detail.result=<首次结果>`
   的审计记录；同键重放直接返回首次结果。重放键必须绑定首次调用的 actor 与入参，
   不一致一律拒绝。同键调用先用 `pg_advisory_xact_lock` 串行化，避免并发双写。
3. **已知业务错误走返回信封**，未预期异常统一 `INTERNAL_ERROR` 且不泄露堆栈。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.roles import ROLE_RANK
from app.db.models.audit import AuditLog
from app.db.models.enums import (
    ActorType,
    ApprovalStatus,
    RequestStatus,
    RequestType,
    UserRole,
)
from app.db.models.projects import ProjectMember
from app.db.models.users import User
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.repositories.projects import MemberRepository
from app.mcp.auth import UserTokenError, verify_user_token
from app.mcp.schemas import ERROR_CODES, ToolErrorInfo, ToolMeta, ToolResponse
from app.mcp.server.database import session_scope
from app.schemas.request_payload import validate_payload
from app.services.permission_service import has_permission

logger = logging.getLogger(__name__)

# 角色等级从 `app.core.roles` 引入（单一事实来源）；此处保留同名导入供既有调用方使用

# 角色隐含的能力（显式 permissions 表可在此基础上追加）
ROLE_CAPABILITIES: dict[UserRole, frozenset[str]] = {
    UserRole.OWNER: frozenset(
        {"resource.request", "resource.access", "deploy.request", "deploy.trigger", "perm.grant"}
    ),
    UserRole.MAINTAINER: frozenset(
        {"resource.request", "resource.access", "deploy.request", "deploy.trigger"}
    ),
    UserRole.DEVELOPER: frozenset({"resource.request", "resource.access", "deploy.request"}),
    UserRole.VIEWER: frozenset({"resource.access"}),
}

# 权限码所需的最低角色，用于拦截越级授权
CODE_MIN_ROLE: dict[str, UserRole] = {
    "perm.grant": UserRole.OWNER,
    "deploy.trigger": UserRole.MAINTAINER,
    "deploy.request": UserRole.DEVELOPER,
    "resource.request": UserRole.DEVELOPER,
    "resource.access": UserRole.VIEWER,
}
DEFAULT_CODE_MIN_ROLE = UserRole.DEVELOPER


class ToolFailure(Exception):
    """可预期的工具业务错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}
        super().__init__(message)

    @property
    def retryable(self) -> bool:
        return ERROR_CODES.get(self.code, False)


@dataclass(frozen=True, slots=True)
class ToolContext:
    """一次工具调用的上下文。"""

    tool: str
    actor_id: int
    user: User
    session: AsyncSession
    idempotency_key: str | None


HandlerFn = Callable[[Any, ToolContext], Awaitable[dict[str, Any]]]


# ------------------------------ 身份与权限 ------------------------------


def sanitize_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """剔除用户令牌，保证审计/重放指纹/日志不落凭证原文。"""
    return {key: value for key, value in arguments.items() if key != "actor_token"}


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


async def load_actor(session: AsyncSession, actor_id: int) -> User:
    user = await session.get(User, actor_id)
    if user is None:
        raise ToolFailure("NOT_FOUND", f"用户 {actor_id} 不存在")
    if not user.is_active:
        raise ToolFailure("PERMISSION_DENIED", f"用户 {actor_id} 已停用")
    return user


async def require_member(session: AsyncSession, *, project_id: int, actor_id: int) -> UserRole:
    role = await MemberRepository(session).role_of(project_id, actor_id)
    if role is None:
        raise ToolFailure(
            "PERMISSION_DENIED", f"用户 {actor_id} 不是项目 {project_id} 的成员"
        )
    return role


async def require_capability(
    session: AsyncSession, *, project_id: int, actor_id: int, code: str
) -> UserRole:
    """要求 actor 在项目内具备某个能力：角色隐含能力或显式授权任一即可。"""
    role = await require_member(session, project_id=project_id, actor_id=actor_id)
    if code in ROLE_CAPABILITIES[role]:
        return role
    if await has_permission(
        session, project_id=project_id, user_id=actor_id, permission_code=code
    ):
        return role
    raise ToolFailure("PERMISSION_DENIED", f"用户 {actor_id} 缺少权限 {code}")


async def member_project_ids(session: AsyncSession, actor_id: int) -> list[int]:
    rows = await session.scalars(
        select(ProjectMember.project_id).where(ProjectMember.user_id == actor_id)
    )
    return [int(item) for item in rows.all()]


def ensure_no_escalation(actor_role: UserRole, codes: Sequence[str]) -> None:
    """禁止授予高于自身角色的权限码。"""
    for code in codes:
        required = CODE_MIN_ROLE.get(code, DEFAULT_CODE_MIN_ROLE)
        if ROLE_RANK[actor_role] < ROLE_RANK[required]:
            raise ToolFailure(
                "ESCALATION_FORBIDDEN",
                f"角色 {actor_role.value} 不能授予 {code}（需要 {required.value}）",
                details={"code": code, "required_role": required.value},
            )


# ------------------------------ 已审批申请单 ------------------------------


async def require_approved_request(
    session: AsyncSession,
    *,
    request_id: int,
    actor_id: int,
    project_id: int,
    request_type: RequestType,
    not_approved_code: str = "REQUEST_NOT_APPROVED",
) -> OpRequest:
    """加载并锁定一张"已审批通过"的申请单。

    工作流的 `assert_executable` 只是第一道闸门，MCP 侧必须独立复核：
    申请单类型、项目归属、申请人、任务归属、申请单状态与 `approvals` 记录
    必须同时满足；任何一项不一致都拒绝执行。行锁用于串行化同一申请单的
    并发执行，避免换幂等键重复产生副作用。
    """
    request = await session.scalar(
        select(OpRequest).where(OpRequest.id == request_id).with_for_update()
    )
    if request is None or request.type != request_type:
        raise ToolFailure(
            "NOT_FOUND",
            f"申请单 {request_id} 不存在或类型不匹配",
            details={"request_id": request_id, "expected_type": request_type.value},
        )
    if request.project_id != project_id:
        raise ToolFailure(
            "PERMISSION_DENIED",
            "申请单不属于该项目，拒绝执行",
            details={"request_id": request.id, "request_project_id": request.project_id},
        )
    if request.applicant_id != actor_id:
        raise ToolFailure(
            "PERMISSION_DENIED",
            "只能执行自己名下的申请单，拒绝冒充他人",
            details={"request_id": request.id, "applicant_id": request.applicant_id},
        )
    task = await session.get(Task, request.task_id)
    if task is None or task.user_id != actor_id:
        raise ToolFailure(
            "PERMISSION_DENIED",
            "申请单所属任务不属于该调用者",
            details={"request_id": request.id, "task_id": str(request.task_id)},
        )

    status = RequestStatus(request.status)
    if status != RequestStatus.APPROVED:
        raise ToolFailure(
            not_approved_code,
            f"申请单 {request.request_no} 当前状态为 {status.value}，未通过审批不能执行",
            details={"request_id": request.id, "status": status.value},
        )

    approvals = list(
        (
            await session.scalars(
                select(Approval).where(Approval.request_id == request.id).order_by(Approval.id)
            )
        ).all()
    )
    blocked = [
        ApprovalStatus(item.status).value
        for item in approvals
        if ApprovalStatus(item.status) != ApprovalStatus.APPROVED
    ]
    if not approvals or blocked:
        raise ToolFailure(
            not_approved_code,
            f"申请单 {request.request_no} 缺少已通过的审批记录，拒绝执行",
            details={"request_id": request.id, "approval_statuses": blocked},
        )
    return request


def ensure_request_payload_matches(
    request: OpRequest,
    expected: dict[str, Any],
    *,
    approved: dict[str, Any] | None = None,
    error_code: str = "REQUEST_PAYLOAD_MISMATCH",
) -> None:
    """完整 payload 相等比较：调用方必须传入该类型的**全量规范字段**。

    两侧都必须是 `validate_payload()` 归一化后的完整结构；不允许只比较
    当前工具 schema 恰好认识的子集，否则新增/可选字段会被静默遗漏。
    `approved` 可传入预先归一化的申请内容，未传时按申请单类型重新规范化。
    """
    approved_payload = (
        approved
        if approved is not None
        else validate_payload(request.type.value, request.payload or {})
    )
    mismatched = {
        field: {
            "approved": approved_payload.get(field),
            "requested": expected.get(field),
        }
        for field in sorted(set(approved_payload) | set(expected))
        if approved_payload.get(field) != expected.get(field)
    }
    if mismatched:
        raise ToolFailure(
            error_code,
            f"申请单 {request.request_no} 的申请内容与本次执行入参不一致，拒绝执行",
            details={"request_id": request.id, "mismatched": mismatched},
        )


def mark_request_executed(request: OpRequest, now: datetime) -> None:
    """执行成功时在同一事务内消费申请单，防止换幂等键重复执行。"""
    request.status = RequestStatus.SUCCEEDED
    request.executed_at = now


# ------------------------------ 幂等与审计 ------------------------------


def _audit_action(tool: str) -> str:
    return f"mcp.{tool}"


def _audit_target(data: dict[str, Any]) -> tuple[str, str]:
    if "deployment_id" in data:
        return "deployment", str(data["deployment_id"])
    if "change_id" in data:
        return "change_request", str(data["change_id"])
    if "resource_ids" in data:
        # target_id 取主键，与 deployment/change/user 的口径一致
        return "resource", ",".join(str(item) for item in data.get("resource_ids") or [])
    if "user_id" in data:
        return "permission", str(data["user_id"])
    return "tool", ""


def _arguments_digest(arguments: dict[str, Any]) -> str:
    """入参规范化哈希：排序键 + 紧凑分隔符，字段顺序不同也视为同一请求。"""
    canonical = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def find_replay(
    session: AsyncSession,
    *,
    tool: str,
    idempotency_key: str,
    actor_id: int,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """同键重放查询；先加事务级咨询锁，避免并发同键双写。

    重放结果只在 actor 与入参都一致时返回：换人复用键或改动参数都会拒绝，
    防止他人借幂等键读取首次结果，也防止同键执行不同操作。
    """
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtext(f"{_audit_action(tool)}:{idempotency_key}")))
    )
    detail = AuditLog.detail
    row = await session.scalar(
        select(AuditLog)
        .where(
            AuditLog.action == _audit_action(tool),
            detail["idempotency_key"].astext == idempotency_key,
        )
        .order_by(AuditLog.id.desc())
        .limit(1)
    )
    if row is None:
        return None
    if row.actor_id != actor_id:
        raise ToolFailure(
            "IDEMPOTENCY_KEY_REUSED",
            "幂等键已被其他调用方使用，拒绝重放",
            details={"tool": tool},
        )
    stored = (row.detail or {}).get("arguments")
    if not isinstance(stored, dict) or _arguments_digest(stored) != _arguments_digest(arguments):
        raise ToolFailure(
            "IDEMPOTENCY_KEY_REUSED",
            "幂等键已用于不同的入参，拒绝重放",
            details={"tool": tool},
        )
    result = (row.detail or {}).get("result")
    return result if isinstance(result, dict) else None


def _task_id_of(arguments: dict[str, Any]) -> uuid.UUID | None:
    raw = arguments.get("task_id")
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


async def _resolve_task_id(
    session: AsyncSession, *, arguments: dict[str, Any], data: dict[str, Any]
) -> uuid.UUID | None:
    """审计 task_id：优先取入参，其次由 change_id 反查变更单所属任务。"""
    task_id = _task_id_of(arguments)
    if task_id is not None:
        return task_id
    change_id = data.get("change_id") or arguments.get("change_id")
    if isinstance(change_id, int):
        change = await session.get(OpRequest, change_id)
        if change is not None:
            return change.task_id
    return None


async def record_audit(
    session: AsyncSession,
    *,
    tool: str,
    actor_id: int,
    idempotency_key: str | None,
    arguments: dict[str, Any],
    data: dict[str, Any],
) -> None:
    target_type, target_id = _audit_target(data)
    task_id = await _resolve_task_id(session, arguments=arguments, data=data)
    session.add(
        AuditLog(
            actor_type=ActorType.AGENT,
            actor_id=actor_id,
            action=_audit_action(tool),
            target_type=target_type,
            target_id=target_id or "-",
            task_id=task_id,
            detail={
                "idempotency_key": idempotency_key,
                "project_id": arguments.get("project_id"),
                "arguments": sanitize_arguments(arguments),
                "result": data,
            },
        )
    )
    await session.flush()


async def record_rejection(
    *,
    tool: str,
    actor_id: int | None,
    idempotency_key: str | None,
    arguments: dict[str, Any],
    failure: ToolFailure,
) -> None:
    """拒绝/失败尝试单独落审计（独立事务，不受主事务回滚影响）。"""
    try:
        async with session_scope() as session:
            session.add(
                AuditLog(
                    actor_type=ActorType.AGENT,
                    actor_id=actor_id,
                    action=f"{_audit_action(tool)}.rejected",
                    target_type="tool",
                    target_id="-",
                    task_id=_task_id_of(arguments),
                    detail={
                        "idempotency_key": idempotency_key,
                        "project_id": arguments.get("project_id"),
                        "arguments": sanitize_arguments(arguments),
                        "error": {"code": failure.code, "message": failure.message},
                    },
                )
            )
    except Exception:
        logger.exception(
            "mcp.audit_rejected_failed",
            extra={"event": "audit", "tool": tool, "error_code": failure.code},
        )


# ------------------------------ 执行入口 ------------------------------


def _envelope_ok(
    tool: str,
    data: dict[str, Any],
    *,
    started: float,
    idempotency_key: str | None,
    replayed: bool = False,
) -> dict[str, Any]:
    return ToolResponse(
        ok=True,
        data=data,
        meta=ToolMeta(
            tool=tool,
            duration_ms=int((time.perf_counter() - started) * 1000),
            idempotency_key=idempotency_key,
            replayed=replayed,
        ),
    ).model_dump(mode="json")


def _envelope_error(tool: str, failure: ToolFailure, started: float) -> dict[str, Any]:
    logger.warning(
        "mcp.tool_failed",
        extra={"event": "tool", "tool": tool, "error_code": failure.code},
    )
    return ToolResponse(
        ok=False,
        data=None,
        error=ToolErrorInfo(
            code=failure.code,
            message=failure.message,
            retryable=failure.retryable,
            details=failure.details,
        ),
        meta=ToolMeta(tool=tool, duration_ms=int((time.perf_counter() - started) * 1000)),
    ).model_dump(mode="json")


def _validation_failure(exc: ValidationError) -> ToolFailure:
    errors = [
        {"loc": ".".join(str(part) for part in err.get("loc", ())), "msg": err.get("msg", "")}
        for err in exc.errors()
    ]
    return ToolFailure("INVALID_ARGUMENT", "入参校验失败", details={"errors": errors})


async def execute(
    tool: str,
    model: type[BaseModel],
    arguments: dict[str, Any],
    handler: HandlerFn,
    *,
    write: bool,
    actor: int,
) -> dict[str, Any]:
    """统一执行一个工具调用：先验用户令牌，再入参校验、幂等、审计与异常包装。

    `actor` 只是调用方声明值，仅用于与令牌 `sub` 做一致性比对；
    真正的身份以验签后的 `claims.user_id` 为准。`actor_token` 永不进入
    重放指纹、审计明细或日志。
    """
    started = time.perf_counter()
    settings = get_settings()
    raw_arguments = arguments if isinstance(arguments, dict) else {}
    sanitized_raw = sanitize_arguments(raw_arguments)

    raw_token = raw_arguments.get("actor_token")
    if not isinstance(raw_token, str) or not raw_token:
        failure = ToolFailure("UNAUTHORIZED", "缺少用户身份令牌，拒绝调用")
        await record_rejection(
            tool=tool,
            actor_id=_positive_int(raw_arguments.get("actor")),
            idempotency_key=None,
            arguments=sanitized_raw,
            failure=failure,
        )
        return _envelope_error(tool, failure, started)

    try:
        claims = verify_user_token(
            raw_token,
            tool=tool,
            secret=settings.mcp_user_token_secret.get_secret_value(),
        )
    except UserTokenError as exc:
        failure = ToolFailure(exc.code, exc.message)
        await record_rejection(
            tool=tool,
            actor_id=None,
            idempotency_key=None,
            arguments=sanitized_raw,
            failure=failure,
        )
        return _envelope_error(tool, failure, started)

    try:
        params = model.model_validate(raw_arguments)
    except ValidationError as exc:
        failure = _validation_failure(exc)
        await record_rejection(
            tool=tool,
            actor_id=claims.user_id,
            idempotency_key=None,
            arguments=sanitized_raw,
            failure=failure,
        )
        return _envelope_error(tool, failure, started)

    if getattr(params, "actor", None) != claims.user_id:
        failure = ToolFailure(
            "UNAUTHORIZED",
            "actor 与用户身份令牌不一致，拒绝冒充",
            details={"token_sub": claims.user_id},
        )
        await record_rejection(
            tool=tool,
            actor_id=claims.user_id,
            idempotency_key=None,
            arguments=sanitized_raw,
            failure=failure,
        )
        return _envelope_error(tool, failure, started)

    idempotency_key = getattr(params, "idempotency_key", None)
    if write and not isinstance(idempotency_key, str):
        return _envelope_error(
            tool, ToolFailure("INVALID_ARGUMENT", "写工具必须提供 idempotency_key"), started
        )

    effective_arguments = sanitize_arguments(params.model_dump(mode="json"))
    try:
        async with session_scope() as session:
            user = await load_actor(session, claims.user_id)
            context = ToolContext(
                tool=tool,
                actor_id=user.id,
                user=user,
                session=session,
                idempotency_key=idempotency_key if isinstance(idempotency_key, str) else None,
            )
            if write:
                assert idempotency_key is not None
                replay = await find_replay(
                    session,
                    tool=tool,
                    idempotency_key=idempotency_key,
                    actor_id=context.actor_id,
                    arguments=effective_arguments,
                )
                if replay is not None:
                    logger.info(
                        "mcp.tool_replayed",
                        extra={"event": "tool", "tool": tool},
                    )
                    return _envelope_ok(
                        tool,
                        replay,
                        started=started,
                        idempotency_key=idempotency_key,
                        replayed=True,
                    )

            data = await handler(params, context)

            if write:
                assert idempotency_key is not None
                await record_audit(
                    session,
                    tool=tool,
                    actor_id=context.actor_id,
                    idempotency_key=idempotency_key,
                    arguments=effective_arguments,
                    data=data,
                )
            return _envelope_ok(
                tool, data, started=started, idempotency_key=idempotency_key
            )
    except ToolFailure as exc:
        await record_rejection(
            tool=tool,
            actor_id=claims.user_id,
            idempotency_key=idempotency_key if isinstance(idempotency_key, str) else None,
            arguments=sanitized_raw,
            failure=exc,
        )
        return _envelope_error(tool, exc, started)
    except AppError as exc:
        failure = ToolFailure(exc.code, exc.message, details=exc.details)
        await record_rejection(
            tool=tool,
            actor_id=claims.user_id,
            idempotency_key=idempotency_key if isinstance(idempotency_key, str) else None,
            arguments=sanitized_raw,
            failure=failure,
        )
        return _envelope_error(tool, failure, started)
    except Exception:
        logger.exception("mcp.tool_crashed", extra={"event": "tool", "tool": tool})
        return _envelope_error(tool, ToolFailure("INTERNAL_ERROR", "工具内部错误"), started)
