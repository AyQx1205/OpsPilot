"""流程编排服务：取证 → 判定 → 建单 → 审批 → 执行台账。

节点的代码只负责状态读写，所有数据库访问与并发控制都集中在这里：

1. `evaluate_task`：从工具上下文与数据库补齐证据，调用纯函数策略引擎；
2. `create_requests`：幂等创建 `op_requests` 与 `approvals`（恢复工作流不会重复建单）；
3. `decide_task`：审批决策的状态机迁移（CAS），重复处理显式冲突；
4. `claim_step` / `finish_step`：`executions` 幂等台账，事务级咨询锁串行化同键调用；
5. `expire_approvals`：审批超时（阶段六由脚本触发，阶段七交给 Celery beat）。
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
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import clock
from app.core.errors import ConflictError, NotFoundError
from app.core.ids import payload_hash
from app.db.models.audit import AuditLog
from app.db.models.enums import (
    ActorType,
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
    RequestType,
    UserRole,
)
from app.db.models.projects import Project
from app.db.models.workflow import Approval, Execution, OpRequest
from app.db.repositories.projects import MemberRepository, ProjectRepository
from app.db.repositories.workflow import (
    ApprovalRepository,
    ExecutionRepository,
    OpRequestRepository,
    mark_request_status,
)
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
RISK_OWNER_ONLY = 3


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


async def decide_task(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    decision: str,
    approver_id: int | None,
    comment: str,
    now: datetime,
    expected_approval_id: int | None = None,
) -> dict[str, Any]:
    """把一次审批决策落到该任务的全部审批单上（整单审批，同进同退）。

    重复处理返回 409（`expected_approval_id` 指定的审批单已不是 pending）。
    """
    if decision not in DECISION_TO_APPROVAL:
        raise ConflictError(f"非法审批决策：{decision}", code="INVALID_APPROVAL_DECISION")

    target_status = DECISION_TO_APPROVAL[decision]
    # 整单审批：先按 id 顺序锁住全部审批单，再读取状态，避免并发决策互相覆盖
    approvals = list(
        await ApprovalRepository(session).list_by_task(task_id, for_update=True)
    )
    if not approvals:
        raise NotFoundError(f"任务 {task_id} 没有待审批记录")

    if expected_approval_id is not None:
        expected = next((item for item in approvals if item.id == expected_approval_id), None)
        if expected is None:
            raise NotFoundError(f"审批单 {expected_approval_id} 不存在")
        if expected.status != ApprovalStatus.PENDING:
            raise ConflictError(
                f"审批单 {expected_approval_id} 当前状态为 {expected.status.value}，不能重复处理",
                code="APPROVAL_ALREADY_DECIDED",
                details={"approval_id": expected.id, "status": expected.status.value},
            )

    if decision != "timeout":
        # 拿到锁后复核有效期，避免"先读到未过期、再加锁时已过期"仍被通过
        expired = next(
            (
                item
                for item in approvals
                if ApprovalStatus(item.status) == ApprovalStatus.PENDING
                and item.expires_at < now
            ),
            None,
        )
        if expired is not None:
            raise ConflictError(
                f"审批单 {expired.id} 已于 {expired.expires_at.isoformat()} 过期",
                code="APPROVAL_EXPIRED",
                details={"approval_id": expired.id},
            )

    changed = 0
    for approval in approvals:
        current = ApprovalStatus(approval.status)
        if current != ApprovalStatus.PENDING:
            if current != target_status:
                raise ConflictError(
                    f"审批单 {approval.id} 状态为 {current.value}，与本次决策 {decision} 冲突",
                    code="APPROVAL_STATE_CONFLICT",
                    details={"approval_id": approval.id, "status": current.value},
                )
            continue
        approval.status = target_status
        approval.decided_at = now
        approval.approver_id = None if decision == "timeout" else approver_id
        if comment:
            approval.comment = comment
        changed += 1

    request_ids = [item.request_id for item in approvals]
    # 只允许从"待审批"迁移，防止迟到决策覆盖已执行完成的申请单
    await mark_request_status(
        session,
        request_ids,
        DECISION_TO_REQUEST[decision],
        now=now,
        expected=(RequestStatus.PENDING_APPROVAL,),
    )
    for approval in approvals:
        session.add(
            AuditLog(
                actor_type=ActorType.SYSTEM if decision == "timeout" else ActorType.USER,
                actor_id=None if decision == "timeout" else approver_id,
                action=f"approval.{decision}",
                target_type="approval",
                target_id=str(approval.id),
                task_id=task_id,
                request_id=approval.request_id,
                detail={"comment": comment, "decision": decision},
            )
        )
    await session.flush()
    return {
        "decision": decision,
        "approval_ids": [item.id for item in approvals],
        "request_ids": request_ids,
        "changed": changed,
    }


async def expire_approvals(session: AsyncSession, *, now: datetime) -> list[dict[str, Any]]:
    """把超过有效期仍为 pending 的审批置为 expired（幂等）。"""
    # 行锁 + 条件更新：与人工审批竞争时只有一方能完成状态迁移
    rows = await ApprovalRepository(session).list_pending_expired(now, for_update=True)
    expired: list[dict[str, Any]] = []
    for approval in rows:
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
            }
        )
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

    unapproved = [
        item.request_no
        for item in requests
        if RequestStatus(item.status) != RequestStatus.APPROVED
    ]
    if unapproved:
        raise ExecutionBlocked(
            "REQUEST_NOT_APPROVED", f"申请单 {', '.join(unapproved)} 未处于 approved 状态"
        )


# ------------------------------ 执行台账 ------------------------------


async def claim_step(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    request_id: int | None,
    step_no: int,
    tool: str,
    key: str,
    args: dict[str, Any],
) -> Execution:
    """领取一个执行步骤：同键串行化，已成功则直接复用。"""
    repository = ExecutionRepository(session)
    await repository.lock_key(key)
    execution = await repository.get_by_key(key)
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
        )
        session.add(execution)
    elif execution.status != ExecutionStatus.SUCCEEDED:
        if execution.status != ExecutionStatus.RUNNING:
            execution.attempt = int(execution.attempt) + 1
        execution.status = ExecutionStatus.RUNNING
        execution.error_code = None
        execution.error_message = None
        execution.request_payload = args
    await session.flush()
    return execution


async def finish_step(
    session: AsyncSession,
    *,
    execution: Execution,
    ok: bool,
    data: dict[str, Any] | None = None,
    code: str | None = None,
    message: str | None = None,
    now: datetime,
) -> None:
    execution.status = ExecutionStatus.SUCCEEDED if ok else ExecutionStatus.FAILED
    execution.response_payload = data
    execution.error_code = None if ok else code
    execution.error_message = None if ok else message
    execution.finished_at = now
    await session.flush()
