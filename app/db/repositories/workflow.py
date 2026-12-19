"""流程域仓储：申请单、审批单、执行台账、任务事件。

只做数据访问与行级并发控制，业务判定在 `app.services.workflow_service`。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update

from app.db.models.enums import (
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
    RequestType,
)
from app.db.models.projects import ProjectMember
from app.db.models.workflow import Approval, Execution, OpRequest, Task, TaskEvent
from app.db.repositories.base import BaseRepository, fetch_page


class TaskRepository(BaseRepository):
    async def get(self, task_id: uuid.UUID) -> Task | None:
        return await self.session.get(Task, task_id)

    async def get_by_client_request_id(self, client_request_id: str) -> Task | None:
        return await self.session.scalar(
            select(Task).where(Task.client_request_id == client_request_id)
        )

    async def get_owned(self, task_id: uuid.UUID, user_id: int) -> Task | None:
        """按 owner 直接取任务；不存在与无权同一次查询返回 None。"""
        return await self.session.scalar(
            select(Task).where(Task.id == task_id, Task.user_id == user_id)
        )

    async def next_event_seq(self, task_id: uuid.UUID) -> int:
        await self.session.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(f"task_event:{task_id}")))
        )
        current = await self.session.scalar(
            select(func.max(TaskEvent.seq)).where(TaskEvent.task_id == task_id)
        )
        return int(current or 0) + 1


class OpRequestRepository(BaseRepository):
    async def get(self, request_id: int) -> OpRequest | None:
        return await self.session.get(OpRequest, request_id)

    async def list(
        self,
        *,
        task_id: uuid.UUID | None = None,
        status: RequestStatus | None = None,
        project_id: int | None = None,
        project_ids: Sequence[int] | None = None,
        applicant_id: int | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[OpRequest], int]:
        stmt = select(OpRequest).order_by(OpRequest.id.desc())
        if task_id is not None:
            stmt = stmt.where(OpRequest.task_id == task_id)
        if status is not None:
            stmt = stmt.where(OpRequest.status == status)
        if project_id is not None:
            stmt = stmt.where(OpRequest.project_id == project_id)
        if project_ids is not None:
            stmt = stmt.where(OpRequest.project_id.in_(list(project_ids)))
        if applicant_id is not None:
            stmt = stmt.where(OpRequest.applicant_id == applicant_id)
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)

    async def list_by_task(self, task_id: uuid.UUID) -> Sequence[OpRequest]:
        rows = await self.session.scalars(
            select(OpRequest).where(OpRequest.task_id == task_id).order_by(OpRequest.id)
        )
        return rows.all()

    async def next_request_no(self, now: datetime) -> str:
        """按天分配申请单号；咨询锁 + 最大序号，删除历史行后也不会撞唯一约束。"""
        await self.session.execute(
            select(func.pg_advisory_xact_lock(func.hashtext("op_requests:request_no")))
        )
        prefix = f"REQ-{now:%Y%m%d}-"
        numbers = await self.session.scalars(
            select(OpRequest.request_no).where(OpRequest.request_no.like(f"{prefix}%"))
        )
        max_seq = 0
        for request_no in numbers:
            suffix = str(request_no).rsplit("-", 1)[-1]
            if suffix.isdigit():
                max_seq = max(max_seq, int(suffix))
        return f"{prefix}{max_seq + 1:04d}"

    async def find_same(
        self, *, task_id: uuid.UUID, request_type: RequestType, payload_hash: str
    ) -> OpRequest | None:
        return await self.session.scalar(
            select(OpRequest)
            .where(
                OpRequest.task_id == task_id,
                OpRequest.type == request_type,
                OpRequest.payload_hash == payload_hash,
            )
            .order_by(OpRequest.id.desc())
            .limit(1)
        )

    async def lock_business_key(
        self, *, task_id: uuid.UUID, request_type: RequestType, payload_hash: str
    ) -> None:
        """同一业务键的并发建单串行化；唯一索引仍是最终防线。

        锁只覆盖当前事务，不同 payload 不互相阻塞。
        """
        key = f"op_request:{task_id}:{request_type.value}:{payload_hash}"
        await self.session.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(key)))
        )

    async def find_active_duplicate(
        self,
        *,
        project_id: int,
        request_type: RequestType,
        payload_hash: str,
        since: datetime,
        exclude_task_id: uuid.UUID | None = None,
    ) -> OpRequest | None:
        """同项目、同类型、同内容且仍未终结的申请（重复申请检查）。"""
        active = (
            RequestStatus.PENDING_APPROVAL,
            RequestStatus.APPROVED,
            RequestStatus.EXECUTING,
        )
        stmt = (
            select(OpRequest)
            .where(
                OpRequest.project_id == project_id,
                OpRequest.type == request_type,
                OpRequest.payload_hash == payload_hash,
                OpRequest.status.in_(active),
                OpRequest.created_at >= since,
            )
            .order_by(OpRequest.id.desc())
            .limit(1)
        )
        if exclude_task_id is not None:
            stmt = stmt.where(OpRequest.task_id != exclude_task_id)
        return await self.session.scalar(stmt)

    async def get_visible_to(self, request_id: int, user_id: int) -> OpRequest | None:
        """按项目成员关系在 SQL 侧取申请单：非成员与不存在统一返回 None。"""
        member = (
            select(ProjectMember.id)
            .where(
                ProjectMember.project_id == OpRequest.project_id,
                ProjectMember.user_id == user_id,
            )
            .exists()
        )
        return await self.session.scalar(
            select(OpRequest).where(OpRequest.id == request_id, member)
        )


class ApprovalRepository(BaseRepository):
    async def get(self, approval_id: int) -> Approval | None:
        return await self.session.get(Approval, approval_id)

    async def get_for_update(self, approval_id: int) -> Approval | None:
        return await self.session.scalar(
            select(Approval).where(Approval.id == approval_id).with_for_update()
        )

    async def list(
        self,
        *,
        status: ApprovalStatus | None = None,
        task_id: uuid.UUID | None = None,
        project_ids: Sequence[int] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Approval], int]:
        stmt = select(Approval).order_by(Approval.id.desc())
        if status is not None:
            stmt = stmt.where(Approval.status == status)
        if task_id is not None:
            stmt = stmt.where(Approval.task_id == task_id)
        if project_ids is not None:
            stmt = stmt.join(OpRequest, OpRequest.id == Approval.request_id).where(
                OpRequest.project_id.in_(list(project_ids))
            )
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)

    async def list_by_task(
        self, task_id: uuid.UUID, *, for_update: bool = False
    ) -> Sequence[Approval]:
        stmt = select(Approval).where(Approval.task_id == task_id).order_by(Approval.id)
        if for_update:
            # 整单审批需要锁住该任务的全部审批单，避免并发决策互相覆盖
            stmt = stmt.with_for_update()
        rows = await self.session.scalars(stmt)
        return rows.all()

    async def pending_for_request(self, request_id: int) -> Approval | None:
        return await self.session.scalar(
            select(Approval).where(
                Approval.request_id == request_id, Approval.status == ApprovalStatus.PENDING
            )
        )

    async def get_visible_to(self, approval_id: int, user_id: int) -> Approval | None:
        """按审批单所属申请的项目成员关系取值；非成员与不存在统一返回 None。"""
        member = (
            select(ProjectMember.id)
            .where(
                ProjectMember.project_id == OpRequest.project_id,
                ProjectMember.user_id == user_id,
            )
            .exists()
        )
        return await self.session.scalar(
            select(Approval)
            .join(OpRequest, OpRequest.id == Approval.request_id)
            .where(Approval.id == approval_id, member)
        )

    async def list_pending_expired(
        self, now: datetime, *, limit: int = 100, for_update: bool = False
    ) -> Sequence[Approval]:
        stmt = (
            select(Approval)
            .where(Approval.status == ApprovalStatus.PENDING, Approval.expires_at < now)
            .order_by(Approval.id)
            .limit(limit)
        )
        if for_update:
            stmt = stmt.with_for_update()
        rows = await self.session.scalars(stmt)
        return rows.all()


class ExecutionRepository(BaseRepository):
    async def get_by_slot(
        self, *, task_id: uuid.UUID, request_id: int | None, step_no: int, tool: str
    ) -> Execution | None:
        """按执行槽位查找旧台账，用于升级后复用既有 idempotency_key。"""
        return await self.session.scalar(
            select(Execution)
            .where(
                Execution.task_id == task_id,
                Execution.request_id == request_id,
                Execution.step_no == step_no,
                Execution.tool_name == tool,
            )
            .order_by(Execution.id)
            .limit(1)
        )

    async def get_by_key(self, key: str) -> Execution | None:
        return await self.session.scalar(
            select(Execution).where(Execution.idempotency_key == key)
        )

    async def list_by_task(
        self, task_id: uuid.UUID, *, status: ExecutionStatus | None = None
    ) -> Sequence[Execution]:
        conditions = [Execution.task_id == task_id]
        if status is not None:
            conditions.append(Execution.status == status)
        rows = await self.session.scalars(
            select(Execution).where(*conditions).order_by(Execution.step_no)
        )
        return rows.all()

    async def list_unknown(self, task_id: uuid.UUID) -> Sequence[Execution]:
        """结果不确定的执行记录：供人工核对/对账，不自动重试。"""
        return await self.list_by_task(task_id, status=ExecutionStatus.UNKNOWN)

    async def lock_key(self, key: str) -> None:
        """事务级咨询锁：同一幂等键的并发执行串行化。"""
        await self.session.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(f"execution:{key}")))
        )


class WorkflowRepository:
    """把四个聚合根组合在一起的便捷入口，避免节点里逐个实例化。"""

    def __init__(self, session: Any) -> None:
        self.tasks = TaskRepository(session)
        self.requests = OpRequestRepository(session)
        self.approvals = ApprovalRepository(session)
        self.executions = ExecutionRepository(session)


async def mark_request_status(
    session: Any,
    request_ids: Sequence[int],
    status: RequestStatus,
    *,
    now: datetime | None = None,
    expected: Sequence[RequestStatus] | None = None,
) -> int:
    """更新申请单状态，返回实际更新行数。

    `expected` 非空时只允许从指定状态迁移，用于审批/过期等竞争路径，
    防止迟到操作把已执行完成的申请单回退。
    """
    if not request_ids:
        return 0
    values: dict[str, Any] = {"status": status}
    if status == RequestStatus.APPROVED and now is not None:
        values["approved_at"] = now
    if status in (RequestStatus.SUCCEEDED, RequestStatus.FAILED) and now is not None:
        values["executed_at"] = now
    stmt = update(OpRequest).where(OpRequest.id.in_(list(request_ids)))
    if expected is not None:
        stmt = stmt.where(OpRequest.status.in_(list(expected)))
    result = await session.execute(stmt.values(**values))
    return int(getattr(result, "rowcount", 0) or 0)
