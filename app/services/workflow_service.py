"""流程编排服务：取证 → 判定 → 建单 → 审批 → 执行台账。

节点的代码只负责状态读写，所有数据库访问与并发控制都集中在这里：

1. `evaluate_task`：从工具上下文与数据库补齐证据，调用纯函数策略引擎；
2. `create_requests`：幂等创建 `op_requests` 与 `approvals`（恢复工作流不会重复建单）；
3. `record_approval_decision`：人类审批的**唯一写入口**，授权校验与整单迁移都在一个
   事务里完成；worker/Celery/图恢复值都不能创建或改变审批决定；
4. `resolve_task_approvals` / `get_task_approval_resolution`：从数据库推导任务的权威
   审批结果，供恢复前校验与 `approve` 节点只读消费（审批状态不一致时 fail-closed）；
5. `claim_step` / `finish_step`：`executions` 幂等台账，事务级咨询锁串行化同键调用；
6. `expire_approvals`：系统超时的唯一迁移路径（阶段六由脚本触发，阶段七交给 Celery beat）。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import clock
from app.core.errors import ConflictError, ForbiddenError, NotFoundError
from app.core.ids import payload_hash
from app.db.models.audit import AuditLog
from app.db.models.enums import (
    ActorType,
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.projects import Project
from app.db.models.users import User
from app.db.models.workflow import Approval, Execution, OpRequest, Task
from app.db.repositories.projects import MemberRepository, ProjectRepository
from app.db.repositories.workflow import (
    ApprovalRepository,
    ExecutionRepository,
    OpRequestRepository,
    mark_request_status,
)
from app.mcp.server.guard import ROLE_RANK
from app.schemas.request_payload import validate_payload
from app.services.policy_engine import Evidence, ProjectFacts, evaluate

logger = logging.getLogger(__name__)

DECISION_TO_APPROVAL: dict[str, ApprovalStatus] = {
    "approved": ApprovalStatus.APPROVED,
    "rejected": ApprovalStatus.REJECTED,
    "timeout": ApprovalStatus.EXPIRED,
}
DECISION_TO_REQUEST: dict[str, RequestStatus] = {
    "approved": RequestStatus.APPROVED,
    "rejected": RequestStatus.REJECTED,
    "timeout": RequestStatus.EXPIRED,
}
# 人类审批只能写入这两个终态；timeout 只能由 `expire_approvals` 产生
HUMAN_APPROVAL_DECISIONS: frozenset[str] = frozenset({"approved", "rejected"})
# 审批终态 -> 恢复消息里使用的决定（与 DECISION_TO_APPROVAL 互为逆映射）
APPROVAL_STATUS_TO_DECISION: dict[ApprovalStatus, str] = {
    ApprovalStatus.APPROVED: "approved",
    ApprovalStatus.REJECTED: "rejected",
    ApprovalStatus.EXPIRED: "timeout",
}
RISK_OWNER_ONLY = 3


class ApprovalResolutionUnavailable(RuntimeError):
    """审批恢复无法继续：决定未落库、数据不一致或恢复值非法（调用方应安全跳过）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class ExecutionBlocked(RuntimeError):
    """执行前置条件不满足（未审批 / 策略拒绝 / 状态冲突）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@asynccontextmanager
async def transaction(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """一个节点步骤一个事务：正常提交，异常回滚。"""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def business_now(settings: Any) -> datetime:
    """业务时区下的当前时间（变更窗口按业务时区判定）。"""
    tz_name = str(getattr(settings, "business_timezone", "Asia/Shanghai"))
    return clock.now().astimezone(ZoneInfo(tz_name))


async def resolve_project(
    session: AsyncSession, *, project_id: int | None, slots: dict[str, Any] | None
) -> Project | None:
    repository = ProjectRepository(session)
    if project_id is not None:
        return await repository.get(project_id)
    code = (slots or {}).get("project_code")
    if isinstance(code, str) and code:
        return await repository.get_by_code(code)
    return None


def _check_of(checks: dict[str, Any], index: int, tool: str) -> dict[str, Any] | None:
    """按 draft 下标读取取证结果，避免同工具多 draft 串号。"""
    value = checks.get(f"{index}:{tool}")
    return value if isinstance(value, dict) else None


def build_evidence(state: dict[str, Any]) -> Evidence:
    """把 `gather` 节点取得的只读证据按 draft 下标归集。"""
    checks = (state.get("tool_context") or {}).get("checks") or {}

    evidence = Evidence()
    for index, draft in enumerate(state.get("drafts") or []):
        if draft["type"] == "resource":
            quota = _check_of(checks, index, "check_quota")
            if quota is not None:
                evidence.quota[index] = quota
        elif draft["type"] == "deploy":
            deployment = _check_of(checks, index, "query_deployment")
            if deployment is not None:
                evidence.deployment[index] = list(deployment.get("items") or [])
        elif draft["type"] == "permission":
            members = _check_of(checks, index, "query_project_members")
            if members is not None:
                evidence.members[index] = list(members.get("items") or [])
            permission = _check_of(checks, index, "check_permission")
            if permission is not None:
                evidence.permission[index] = permission
    return evidence


async def _fill_duplicates(
    session: AsyncSession,
    *,
    state: dict[str, Any],
    project: Project | None,
    evidence: Evidence,
    now: datetime,
    settings: Any,
) -> None:
    if project is None:
        return
    task_uuid = _task_uuid(state.get("task_id"))
    since = now - timedelta(hours=int(getattr(settings, "duplicate_window_hours", 24)))
    repository = OpRequestRepository(session)
    for index, draft in enumerate(state.get("drafts") or []):
        try:
            payload = validate_payload(draft["type"], draft["payload"])
        except ValidationError:
            continue
        hit = await repository.find_active_duplicate(
            project_id=project.id,
            request_type=RequestType(draft["type"]),
            payload_hash=payload_hash(payload),
            since=since,
            exclude_task_id=task_uuid,
        )
        if hit is not None:
            evidence.duplicate[index] = {
                "request_no": hit.request_no,
                "status": hit.status.value,
            }


def _task_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value:
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


async def evaluate_task(
    session: AsyncSession, *, state: dict[str, Any], settings: Any
) -> dict[str, Any]:
    """完整策略判定：项目事实 + 工具证据 + 重复申请 → 策略报告。"""
    drafts = state.get("drafts") or []
    project = await resolve_project(
        session, project_id=state.get("project_id"), slots=state.get("slots") or {}
    )
    actor_id = state.get("user_id")
    role = None
    if project is not None and isinstance(actor_id, int):
        role = await MemberRepository(session).role_of(project.id, actor_id)

    facts = (
        ProjectFacts(
            project_id=project.id,
            code=project.code,
            env=project.env.value,
            owner_id=project.owner_id,
            actor_role=role.value if role is not None else None,
        )
        if project is not None
        else None
    )
    evidence = build_evidence(state)
    now = business_now(settings)
    await _fill_duplicates(
        session, state=state, project=project, evidence=evidence, now=now, settings=settings
    )
    cited = [
        str(item.get("chunk_id"))
        for item in (state.get("knowledge") or [])[:3]
        if item.get("chunk_id")
    ]
    return evaluate(
        drafts=drafts, project=facts, evidence=evidence, now=now, cited_chunks=cited
    )


# ------------------------------ 建单 ------------------------------


@dataclass(frozen=True, slots=True)
class CreatedRequests:
    request_ids: list[int]
    request_nos: list[str]
    approval_ids: list[int]

    def as_state(self) -> dict[str, Any]:
        return {
            "request_ids": list(self.request_ids),
            "request_nos": list(self.request_nos),
            "approval_ids": list(self.approval_ids),
        }


async def create_requests(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    user_id: int,
    project_id: int,
    drafts: Sequence[Any],
    policy: dict[str, Any],
    settings: Any,
) -> CreatedRequests:
    """幂等创建申请单与审批单：同一任务同一内容只会有一条申请单。"""
    now = business_now(settings)
    ttl = timedelta(hours=int(getattr(settings, "approval_ttl_hours", 24)))
    decision = str(policy.get("decision"))
    if decision not in {"allow", "need_approval"}:
        # 未知/拒绝决策一律不得建单：宁可失败也不产生"无审批的已通过申请单"
        raise ValueError(f"策略决策 {decision!r} 不允许创建申请单（fail-closed）")
    need_approval = decision == "need_approval"
    request_repo = OpRequestRepository(session)
    approval_repo = ApprovalRepository(session)

    request_ids: list[int] = []
    request_nos: list[str] = []
    approval_ids: list[int] = []

    for draft in drafts:
        payload = validate_payload(draft["type"], draft["payload"])
        fingerprint = payload_hash(payload)
        request_type = RequestType(draft["type"])
        # 同一业务键先串行化，避免并发 "先查后插" 同时穿透；
        # 数据库唯一索引 uq_op_request_task_type_payload 仍作为最终防线。
        await request_repo.lock_business_key(
            task_id=task_id, request_type=request_type, payload_hash=fingerprint
        )
        request = await request_repo.find_same(
            task_id=task_id, request_type=request_type, payload_hash=fingerprint
        )
        if request is None:
            status = RequestStatus.PENDING_APPROVAL if need_approval else RequestStatus.APPROVED
            request = OpRequest(
                request_no=await request_repo.next_request_no(now),
                task_id=task_id,
                type=request_type,
                project_id=project_id,
                applicant_id=user_id,
                payload=payload,
                payload_hash=fingerprint,
                status=status,
                risk_level=int(policy.get("risk_level") or 0),
                approval_required=need_approval,
                policy_report=policy,
                approved_at=None if need_approval else now,
                version=0,
            )
            session.add(request)
            await session.flush()
            session.add(
                AuditLog(
                    actor_type=ActorType.AGENT,
                    actor_id=user_id,
                    action="request.created",
                    target_type="op_request",
                    target_id=request.request_no,
                    task_id=task_id,
                    request_id=request.id,
                    detail={
                        "type": request_type.value,
                        "project_id": project_id,
                        "decision": decision,
                        "risk_level": request.risk_level,
                        "payload": payload,
                    },
                )
            )

        request_ids.append(request.id)
        request_nos.append(request.request_no)

        if need_approval:
            approval = await approval_repo.pending_for_request(request.id)
            if approval is None:
                required = (
                    UserRole.OWNER
                    if request.risk_level >= RISK_OWNER_ONLY
                    else UserRole.MAINTAINER
                )
                approval = Approval(
                    request_id=request.id,
                    task_id=task_id,
                    status=ApprovalStatus.PENDING,
                    required_role=required,
                    expires_at=now + ttl,
                )
                session.add(approval)
                await session.flush()
                session.add(
                    AuditLog(
                        actor_type=ActorType.AGENT,
                        actor_id=user_id,
                        action="approval.requested",
                        target_type="approval",
                        target_id=str(approval.id),
                        task_id=task_id,
                        request_id=request.id,
                        detail={
                            "required_role": required.value,
                            "risk_level": request.risk_level,
                            "expires_at": approval.expires_at.isoformat(),
                        },
                    )
                )
            approval_ids.append(approval.id)

    await session.flush()
    return CreatedRequests(
        request_ids=request_ids, request_nos=request_nos, approval_ids=approval_ids
    )


# ------------------------------ 审批 ------------------------------


async def record_approval_decision(
    session: AsyncSession,
    *,
    approval_id: int,
    approver_id: int,
    decision: str,
    comment: str,
    now: datetime,
) -> dict[str, Any]:
    """人类审批的唯一写入口：授权校验与整单迁移在同一个事务里完成。

    调用方（HTTP 接口、脚本、运维工具）只提供"谁、对哪张单、做了什么决定"，
    是否允许审批由这里判定，不能依赖上层先做过检查：

    1. 按 id 顺序锁住该任务全部审批单（整单审批，与超时扫描的锁顺序一致）；
    2. 校验目标审批存在、关联申请与任务一致、同任务申请属于同一项目；
    3. 校验审批人存在且启用、是项目成员、满足该任务最高 `required_role`；
    4. `approved` 禁止申请人审批自己的申请（`rejected` 语义保持不变）；
    5. 审批单必须仍是 pending 且未过期，重复处理返回 `APPROVAL_ALREADY_DECIDED`；
    6. 同事务迁移全部审批单与申请单，并为每张审批单写一条审计。
    """
    if decision not in HUMAN_APPROVAL_DECISIONS:
        raise ConflictError(f"非法审批决策：{decision}", code="INVALID_APPROVAL_DECISION")

    repository = ApprovalRepository(session)
    target = await repository.get(approval_id)
    if target is None:
        raise NotFoundError(f"审批单 {approval_id} 不存在")

    # 锁顺序：先锁任务行，再锁审批行/申请行。任务终结（_finalize_related）也先锁任务，
    # 因此审批命令与任务收尾串行化，不会出现"任务已终结、审批又被批准并重新 queued"。
    task = await session.get(Task, target.task_id, with_for_update=True)
    if task is None:
        raise NotFoundError(f"任务 {target.task_id} 不存在")
    if TaskStatus(task.status) is not TaskStatus.WAITING_APPROVAL:
        already_decided = ApprovalStatus(target.status) != ApprovalStatus.PENDING
        raise ConflictError(
            f"任务 {target.task_id} 当前状态为 {task.status.value}，不能审批",
            code=(
                "APPROVAL_ALREADY_DECIDED"
                if already_decided
                else "TASK_NOT_WAITING_APPROVAL"
            ),
            details={"task_id": str(target.task_id), "status": task.status.value},
        )

    # 整单审批：按 id 顺序锁住该任务的全部审批单，避免并发决策互相覆盖
    approvals = list(await repository.list_by_task(target.task_id, for_update=True))
    target = next((item for item in approvals if item.id == approval_id), None)
    if target is None:
        raise NotFoundError(f"审批单 {approval_id} 不存在")
    if not any(ApprovalStatus(item.status) == ApprovalStatus.PENDING for item in approvals):
        raise ConflictError(
            f"审批单 {approval_id} 所在任务没有待审批记录",
            code="APPROVAL_ALREADY_DECIDED",
            details={"approval_id": approval_id},
        )

    requests = {
        item.id: item
        for item in await OpRequestRepository(session).list_by_task(target.task_id)
    }
    target_request = requests.get(target.request_id)
    if target_request is None:
        raise NotFoundError(f"审批单 {approval_id} 关联的申请单不存在")
    if any(item.task_id != target.task_id for item in requests.values()):
        raise ConflictError(
            f"任务 {target.task_id} 的申请单与审批单归属不一致",
            code="APPROVAL_STATE_CONFLICT",
            details={"task_id": str(target.task_id)},
        )
    project_ids = {item.project_id for item in requests.values()}
    if len(project_ids) != 1:
        raise ConflictError(
            f"任务 {target.task_id} 的申请单跨项目，拒绝审批",
            code="APPROVAL_STATE_CONFLICT",
            details={"project_ids": sorted(project_ids)},
        )
    project_id = target_request.project_id

    approver = await session.get(User, approver_id)
    if approver is None or not approver.is_active:
        raise ForbiddenError(
            f"审批人 {approver_id} 不存在或已停用",
            code="APPROVER_NOT_ALLOWED",
            details={"reason": "approver_missing" if approver is None else "approver_inactive"},
        )

    required = max(approvals, key=lambda item: ROLE_RANK[UserRole(item.required_role)])
    required_role = UserRole(required.required_role)
    approver_role = await MemberRepository(session).role_of(project_id, approver_id)
    if approver_role is None or ROLE_RANK[approver_role] < ROLE_RANK[required_role]:
        raise ForbiddenError(
            f"需要 {required_role.value} 及以上角色才能审批该申请",
            code="APPROVER_NOT_ALLOWED",
            details={
                "required_role": required_role.value,
                "approver_role": approver_role.value if approver_role is not None else None,
            },
        )

    if decision == "approved" and any(
        item.applicant_id == approver_id for item in requests.values()
    ):
        raise ForbiddenError("审批人不得审批自己的申请", code="SELF_APPROVAL_FORBIDDEN")

    current = ApprovalStatus(target.status)
    if current != ApprovalStatus.PENDING:
        raise ConflictError(
            f"审批单 {approval_id} 当前状态为 {current.value}，不能重复处理",
            code="APPROVAL_ALREADY_DECIDED",
            details={"approval_id": approval_id, "status": current.value},
        )

    # 拿到锁后复核有效期，避免"先读到未过期、再加锁时已过期"仍被通过
    pending = [item for item in approvals if ApprovalStatus(item.status) == ApprovalStatus.PENDING]
    expired = next((item for item in pending if item.expires_at < now), None)
    if expired is not None:
        raise ConflictError(
            f"审批单 {expired.id} 已于 {expired.expires_at.isoformat()} 过期",
            code="APPROVAL_EXPIRED",
            details={"approval_id": expired.id},
        )

    # 审批单仍 pending 而申请单已离开待审批态，只可能是数据不一致：拒绝继续，不擅自修正
    drifted = [
        item.request_no
        for item in requests.values()
        if RequestStatus(item.status) != RequestStatus.PENDING_APPROVAL
    ]
    if drifted:
        raise ConflictError(
            f"申请单 {', '.join(drifted)} 不在待审批状态，审批状态不一致",
            code="APPROVAL_STATE_CONFLICT",
            details={"request_nos": drifted},
        )

    target_status = DECISION_TO_APPROVAL[decision]
    for item in approvals:
        # 整单审批：只要有一张已是终态就无法再统一写入，直接冲突
        status = ApprovalStatus(item.status)
        if status != ApprovalStatus.PENDING:
            raise ConflictError(
                f"审批单 {item.id} 状态为 {status.value}，与本次决策 {decision} 冲突",
                code="APPROVAL_STATE_CONFLICT",
                details={"approval_id": item.id, "status": status.value},
            )
        item.status = target_status
        item.decided_at = now
        item.approver_id = approver_id
        if comment:
            item.comment = comment

    request_ids = sorted(requests)
    # 只允许从"待审批"迁移，防止迟到决策覆盖已执行完成的申请单
    await mark_request_status(
        session,
        request_ids,
        DECISION_TO_REQUEST[decision],
        now=now,
        expected=(RequestStatus.PENDING_APPROVAL,),
    )
    for item in approvals:
        session.add(
            AuditLog(
                actor_type=ActorType.USER,
                actor_id=approver_id,
                action=f"approval.{decision}",
                target_type="approval",
                target_id=str(item.id),
                task_id=target.task_id,
                request_id=item.request_id,
                detail={"comment": comment, "decision": decision},
            )
        )
    # 与审批决定同事务登记 approval_resume 动作：消息只携带版本号，决定已落库。
    # task 已在本事务开始处加锁，且已确认 waiting_approval。
    task.action = "approval_resume"
    task.action_version = int(task.action_version) + 1
    task.status = TaskStatus.QUEUED
    action_version = int(task.action_version)
    await session.flush()
    return {
        "task_id": target.task_id,
        "decision": decision,
        "approver_id": approver_id,
        "comment": comment,
        "decided_at": now,
        "approval_ids": [item.id for item in approvals],
        "request_ids": request_ids,
        "changed": len(approvals),
        "action_version": action_version,
    }


def resolve_approval_rows(
    approvals: Sequence[Approval],
) -> tuple[dict[str, Any] | None, str]:
    """从审批单集合推导唯一权威结果，返回 (结果, 原因码)。

    结果只来自数据库：`approver_id`/`comment`/`decided_at` 不取自任何消息；
    pending 与终态混合、或不同终态混合一律视为数据不一致（fail-closed）。
    """
    if not approvals:
        return None, "APPROVALS_MISSING"
    statuses = {ApprovalStatus(item.status) for item in approvals}
    if ApprovalStatus.PENDING in statuses:
        return None, "APPROVAL_PENDING"
    if len(statuses) != 1:
        return None, "APPROVAL_INCONSISTENT"
    status = next(iter(statuses))
    decision = APPROVAL_STATUS_TO_DECISION.get(status)
    if decision is None:
        return None, "APPROVAL_INCONSISTENT"

    decided = [item for item in approvals if item.decided_at is not None]
    latest = max(decided, key=lambda item: (item.decided_at, item.id)) if decided else None
    approver_id = latest.approver_id if latest is not None and decision != "timeout" else None
    return (
        {
            "decision": decision,
            "approver_id": approver_id,
            "comment": (latest.comment or "") if latest is not None else "",
            "decided_at": (
                latest.decided_at.isoformat()
                if latest is not None and latest.decided_at is not None
                else None
            ),
            "approval_ids": [item.id for item in approvals],
            "source": "database",
        },
        "READY",
    )


async def resolve_task_approvals(
    session: AsyncSession, *, task_id: uuid.UUID
) -> tuple[dict[str, Any] | None, str]:
    """读取任务全部审批单并推导权威结果（只读，不加锁）。"""
    approvals = list(await ApprovalRepository(session).list_by_task(task_id))
    return resolve_approval_rows(approvals)


async def get_task_approval_resolution(
    session: AsyncSession, *, task_id: uuid.UUID
) -> dict[str, Any] | None:
    """任务已完整落库的审批结果；None 表示不可恢复（无审批/仍 pending/数据不一致）。"""
    resolution, _ = await resolve_task_approvals(session, task_id=task_id)
    return resolution


async def expire_approvals(session: AsyncSession, *, now: datetime) -> list[dict[str, Any]]:
    """把超过有效期仍为 pending 的审批置为 expired（幂等）。

    锁顺序与人工审批/任务收尾一致：先锁任务行，再锁审批/申请行；只处理
    `waiting_approval` 的任务，避免把已终结任务重新打开。
    """
    candidates = list(await ApprovalRepository(session).list_pending_expired(now))
    by_task: dict[uuid.UUID, list[Approval]] = {}
    for approval in candidates:
        by_task.setdefault(approval.task_id, []).append(approval)

    expired: list[dict[str, Any]] = []
    versions: dict[uuid.UUID, int] = {}
    for task_id in sorted(by_task, key=str):
        task = await session.get(Task, task_id, with_for_update=True)
        if task is None or TaskStatus(task.status) is not TaskStatus.WAITING_APPROVAL:
            continue
        approvals = list(
            await ApprovalRepository(session).list_by_task(task_id, for_update=True)
        )
        changed = False
        for approval in approvals:
            if ApprovalStatus(approval.status) != ApprovalStatus.PENDING:
                continue
            if approval.expires_at >= now:
                continue
            approval.status = ApprovalStatus.EXPIRED
            approval.decided_at = now
            approval.comment = approval.comment or "审批超时未处理"
            await mark_request_status(
                session,
                [approval.request_id],
                RequestStatus.EXPIRED,
                expected=(RequestStatus.PENDING_APPROVAL,),
            )
            session.add(
                AuditLog(
                    actor_type=ActorType.SYSTEM,
                    actor_id=None,
                    action="approval.expired",
                    target_type="approval",
                    target_id=str(approval.id),
                    task_id=approval.task_id,
                    request_id=approval.request_id,
                    detail={"expires_at": approval.expires_at.isoformat()},
                )
            )
            expired.append(
                {
                    "approval_id": approval.id,
                    "request_id": approval.request_id,
                    "task_id": str(approval.task_id),
                    "action_version": None,
                }
            )
            changed = True
        if not changed:
            continue
        # 超时结果与 approval_resume 动作同事务登记（同一任务只递增一次版本）
        task.action = "approval_resume"
        task.action_version = int(task.action_version) + 1
        task.status = TaskStatus.QUEUED
        versions[task_id] = int(task.action_version)
    for item in expired:
        item["action_version"] = versions.get(uuid.UUID(str(item["task_id"])), 0)
    await session.flush()
    return expired


async def assert_executable(
    session: AsyncSession, *, task_id: uuid.UUID, policy: dict[str, Any]
) -> None:
    """执行前断言：策略未拒绝、需要审批的单据已全部 approved。"""
    if policy.get("decision") == "deny":
        raise ExecutionBlocked("POLICY_DENIED", "策略引擎拒绝执行")

    requests = list(await OpRequestRepository(session).list_by_task(task_id))
    if not requests:
        raise ExecutionBlocked("REQUEST_MISSING", "没有对应的申请单，不能执行")

    if policy.get("decision") == "need_approval":
        approvals = list(await ApprovalRepository(session).list_by_task(task_id))
        if not approvals:
            raise ExecutionBlocked("APPROVAL_REQUIRED", "缺少审批单，不能执行需要审批的操作")
        pending = [item for item in approvals if item.status != ApprovalStatus.APPROVED]
        if pending:
            raise ExecutionBlocked(
                "APPROVAL_REQUIRED",
                f"审批未通过（{pending[0].status.value}），不能执行",
            )

    # 允许已开始执行（executing）或已成功（succeeded）的申请继续，支持崩溃恢复的
    # 幂等续跑；真正未审批/被拒绝的申请仍然阻断执行。
    executable_statuses = (
        RequestStatus.APPROVED,
        RequestStatus.EXECUTING,
        RequestStatus.SUCCEEDED,
    )
    unapproved = [
        item.request_no
        for item in requests
        if RequestStatus(item.status) not in executable_statuses
    ]
    if unapproved:
        raise ExecutionBlocked(
            "REQUEST_NOT_APPROVED", f"申请单 {', '.join(unapproved)} 未处于 approved 状态"
        )


# ------------------------------ 执行台账 ------------------------------


async def get_step_success_result(
    session: AsyncSession, *, tool: str, key: str
) -> dict[str, Any] | None:
    """按旧幂等键查找 MCP 成功审计中的 result，用于只读 reconciliation。"""
    audit = await session.scalar(
        select(AuditLog)
        .where(
            AuditLog.action == f"mcp.{tool}",
            AuditLog.detail["idempotency_key"].astext == key,
        )
        .order_by(AuditLog.id.desc())
        .limit(1)
    )
    if audit is None:
        return None
    result = (audit.detail or {}).get("result")
    return result if isinstance(result, dict) else None


async def claim_step(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    request_id: int | None,
    step_no: int,
    tool: str,
    key: str,
    args: dict[str, Any],
    expected_lease_token: str | None = None,
) -> tuple[Execution, bool]:
    """领取一个执行步骤：同键串行化，已成功则直接复用。

    传入 `expected_lease_token` 时先校验任务租约，旧 Worker 抛 `LeaseLost` 且零写入。
    OPS-006：恢复时先按 (task_id, request_id, step_no, tool_name) 查找旧台账，
    找到则复用其 idempotency_key；新执行才使用调用方计算的新键。
    """
    if expected_lease_token is not None:
        await _assert_lease_fenced(session, task_id=task_id, token=expected_lease_token)
    repository = ExecutionRepository(session)
    slot = await repository.get_by_slot(
        task_id=task_id, request_id=request_id, step_no=step_no, tool=tool
    )
    legacy_running = slot is not None and slot.status is ExecutionStatus.RUNNING
    if slot is not None:
        key = slot.idempotency_key
    await repository.lock_key(key)
    execution = slot or await repository.get_by_key(key)
    if execution is None:
        execution = Execution(
            task_id=task_id,
            request_id=request_id,
            step_no=step_no,
            tool_name=tool,
            idempotency_key=key,
            status=ExecutionStatus.RUNNING,
            request_payload=args,
            attempt=1,
            lease_token=expected_lease_token,
        )
        session.add(execution)
    elif execution.status is ExecutionStatus.UNKNOWN:
        # 结果不确定的旧台账：保持原键与原状态，等待人工核对
        return execution, False
    elif execution.status is ExecutionStatus.RUNNING:
        # 旧 RUNNING：不在这里改写 payload/attempt，交由调用方做副作用核对；
        # 绝不以新字段的 args 直接复用旧 key 重试。
        return execution, True
    elif execution.status != ExecutionStatus.SUCCEEDED:
        if execution.status != ExecutionStatus.RUNNING:
            execution.attempt = int(execution.attempt) + 1
        execution.status = ExecutionStatus.RUNNING
        execution.error_code = None
        execution.error_message = None
        execution.request_payload = {**args, "idempotency_key": key}
        execution.lease_token = expected_lease_token or execution.lease_token
    await session.flush()
    return execution, legacy_running


async def finish_step(
    session: AsyncSession,
    *,
    execution: Execution,
    ok: bool,
    data: dict[str, Any] | None = None,
    code: str | None = None,
    message: str | None = None,
    now: datetime,
    status: ExecutionStatus | None = None,
) -> None:
    if status is not None:
        execution.status = status
    else:
        execution.status = ExecutionStatus.SUCCEEDED if ok else ExecutionStatus.FAILED
    execution.response_payload = data
    execution.error_code = None if ok else code
    execution.error_message = None if ok else message
    execution.finished_at = now
    await session.flush()


async def _assert_lease_fenced(
    session: AsyncSession, *, task_id: uuid.UUID, token: str
) -> None:
    """执行台账写入前的租约 fence（与任务结果写入使用同一 token）。"""
    from app.services.lease_service import LeaseLost

    task = await session.get(Task, task_id, with_for_update=True)
    if task is None or task.lease_token != token:
        raise LeaseLost(str(task_id))
    if task.lease_expires_at is not None and task.lease_expires_at < clock.now():
        raise LeaseLost(str(task_id), "任务租约已过期，拒绝写入")
