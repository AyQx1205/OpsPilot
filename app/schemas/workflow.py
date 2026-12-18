"""工作流相关 API 的请求/响应模型。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.db.models.enums import (
    ApprovalStatus,
    ExecutionStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)


class TaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_text: str = Field(min_length=2, max_length=2000, description="自然语言运维需求")
    project_id: int | None = Field(default=None, ge=1, description="可选：直接指定项目")
    client_request_id: str | None = Field(
        default=None, min_length=8, max_length=64, description="提交方幂等键"
    )


class TaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: int
    project_id: int | None
    input_text: str
    status: TaskStatus
    intent: str | None = None
    current_node: str | None = None
    pending: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime


class ClarifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: dict[str, Any] = Field(min_length=1, description="补充的参数，如 {\"target_user\": \"carol\"}")
    # 与 /tasks/{id} 返回的 pending.resume_token 对应，一次性使用
    resume_token: str = Field(min_length=8, max_length=64, description="澄清恢复令牌")


class OpRequestRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    request_no: str
    task_id: uuid.UUID
    type: RequestType
    project_id: int
    applicant_id: int
    payload: dict[str, Any]
    status: RequestStatus
    risk_level: int
    approval_required: bool
    policy_report: dict[str, Any] = Field(default_factory=dict)
    approved_at: datetime | None = None
    executed_at: datetime | None = None
    created_at: datetime


class ApprovalRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    request_id: int
    task_id: uuid.UUID
    status: ApprovalStatus
    required_role: UserRole
    requested_at: datetime
    expires_at: datetime
    approver_id: int | None = None
    decided_at: datetime | None = None
    comment: str | None = None


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str = Field(default="", max_length=500)


class ApprovalDecisionResult(BaseModel):
    approval_id: int
    task_id: uuid.UUID
    decision: str
    status: ApprovalStatus
    request_ids: list[int]
    resumed: bool


class ExecutionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    task_id: uuid.UUID
    request_id: int | None
    step_no: int
    tool_name: str
    idempotency_key: str
    status: ExecutionStatus
    request_payload: dict[str, Any]
    response_payload: dict[str, Any] | None = None
    attempt: int
    error_code: str | None = None
    error_message: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
