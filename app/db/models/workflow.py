"""流程域模型：任务、事件、申请单、审批、执行台账。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, BigIntPrimaryKeyMixin, CreatedAtMixin, TimestampMixin
from app.db.models.enums import (
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
    RequestType,
    TaskEventType,
    TaskStatus,
    UserRole,
    enum_column,
)


class Task(TimestampMixin, Base):
    """一次自然语言运维需求。id 同时作为 LangGraph 的 thread_id。"""

    __tablename__ = "tasks"
    __table_args__ = (
        Index("ix_tasks_status_created", "status", "created_at"),
        Index("ix_tasks_user_created", "user_id", "created_at"),
        Index("ix_tasks_lease_expires", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_request_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    project_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("projects.id"))
    input_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[TaskStatus] = mapped_column(
        enum_column(TaskStatus, "task_status"),
        nullable=False,
        server_default=text("'queued'"),
    )
    current_node: Mapped[str | None] = mapped_column(String(32))
    intent: Mapped[str | None] = mapped_column(String(32))
    slots: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    pending: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    celery_task_id: Mapped[str | None] = mapped_column(String(64))
    # ------------------------------ 执行租约与持久 action ------------------------------
    # 图执行全程持有 task 级租约；写入结果必须携带匹配的 lease_token（fencing）
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 消息只携带 task_id + action_version；action 持久化决定本次要执行什么
    action: Mapped[str] = mapped_column(
        String(32), nullable=False, default="idle", server_default=text("'idle'")
    )
    action_version: Mapped[int] = mapped_column(
        nullable=False, default=0, server_default=text("0")
    )
    # clarify 中断的一次性 resume token 与已接受的补充参数
    clarify_token: Mapped[str | None] = mapped_column(String(64))
    clarify_input: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskEvent(BigIntPrimaryKeyMixin, CreatedAtMixin, Base):
    """任务进度事件，供轮询与排障使用。seq 在任务内自增。"""

    __tablename__ = "task_events"
    __table_args__ = (UniqueConstraint("task_id", "seq", name="uq_task_event_seq"),)

    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(nullable=False)
    node: Mapped[str | None] = mapped_column(String(32))
    event_type: Mapped[TaskEventType] = mapped_column(
        enum_column(TaskEventType, "task_event_type"), nullable=False
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )


class OpRequest(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    """三类业务统一的申请单，类型差异放在 payload。"""

    __tablename__ = "op_requests"
    __table_args__ = (
        Index("ix_requests_status_created", "status", "created_at"),
        Index("ix_requests_task", "task_id"),
        Index(
            "ix_requests_duplicate_check", "project_id", "type", "payload_hash", "created_at"
        ),
        Index("ix_requests_applicant", "applicant_id", "created_at"),
        # 业务唯一键：同一任务、同一类型、同一规范化 payload 只允许一条申请；
        # 与状态无关，重新发起相同操作必须创建新任务。
        Index(
            "uq_op_request_task_type_payload",
            "task_id",
            "type",
            "payload_hash",
            unique=True,
        ),
    )

    request_no: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[RequestType] = mapped_column(enum_column(RequestType, "request_type"), nullable=False)
    project_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("projects.id"), nullable=False)
    applicant_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[RequestStatus] = mapped_column(
        enum_column(RequestStatus, "request_status"),
        nullable=False,
        server_default=text("'draft'"),
    )
    risk_level: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    approval_required: Mapped[bool] = mapped_column(nullable=False, default=False)
    policy_report: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    depends_on: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("op_requests.id"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(nullable=False, default=0)


class Approval(BigIntPrimaryKeyMixin, CreatedAtMixin, Base):
    """审批单。同一申请单同时只能有一条 pending 记录。"""

    __tablename__ = "approvals"
    __table_args__ = (
        Index(
            "uq_approval_pending",
            "request_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_approvals_status_expires", "status", "expires_at"),
    )

    request_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("op_requests.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[ApprovalStatus] = mapped_column(
        enum_column(ApprovalStatus, "approval_status"),
        nullable=False,
        server_default=text("'pending'"),
    )
    required_role: Mapped[UserRole] = mapped_column(
        enum_column(UserRole, "approval_required_role"), nullable=False
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approver_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    comment: Mapped[str | None] = mapped_column(Text)


class Execution(BigIntPrimaryKeyMixin, Base):
    """工具执行台账，也是防重复执行的最终防线（幂等键唯一）。"""

    __tablename__ = "executions"
    __table_args__ = (Index("ix_executions_task_step", "task_id", "step_no"),)

    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    request_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("op_requests.id", ondelete="CASCADE")
    )
    step_no: Mapped[int] = mapped_column(nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    status: Mapped[ExecutionStatus] = mapped_column(
        enum_column(ExecutionStatus, "execution_status"), nullable=False
    )
    request_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    attempt: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    # 该执行记录归属的租约 token，用于旧 Worker 提交隔离
    lease_token: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
