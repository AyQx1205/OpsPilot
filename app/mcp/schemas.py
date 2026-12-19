"""MCP 工具契约（服务端与客户端共用的唯一定义，阶段五定稿）。

约定：
1. 每个工具的入参模型即 MCP `inputSchema` 的事实来源，两侧都从这里引用；
2. 返回值统一为信封 {ok, data, error, meta}，失败也走正常返回而不是协议异常，
   便于 Agent 侧统一处理；
3. 错误码与可重试性集中在 `ERROR_CODES`，避免散落在各处。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.request_payload import ZONE_PATTERN

ResourceTypeName = Literal["vm", "db", "k8s_ns"]
ResourceStatusName = Literal["available", "allocated", "maintenance", "retired"]
EnvName = Literal["staging", "prod"]
RoleName = Literal["owner", "maintainer", "developer", "viewer"]
PermissionCodeName = str

# 错误码 -> 是否可重试（与 docs/mcp-tools.md 第 5 节一致）
ERROR_CODES: dict[str, bool] = {
    "INVALID_ARGUMENT": False,
    "UNAUTHORIZED": False,
    "TOKEN_EXPIRED": False,
    "PERMISSION_DENIED": False,
    "NOT_FOUND": False,
    "QUOTA_EXCEEDED": False,
    "NO_RESOURCE_AVAILABLE": False,
    "PROJECT_ENV_MISMATCH": False,
    "ESCALATION_FORBIDDEN": False,
    "VERSION_NOT_BUILDABLE": False,
    "VERSION_NOT_AVAILABLE": False,
    "ROLLBACK_REQUIRED": False,
    "CHANGE_NOT_APPROVED": False,
    "CHANGE_PAYLOAD_MISMATCH": False,
    "REQUEST_NOT_APPROVED": False,
    "REQUEST_PAYLOAD_MISMATCH": False,
    "DEPLOY_IN_PROGRESS": False,
    "IDEMPOTENT_REPLAY": False,
    "IDEMPOTENCY_KEY_REUSED": False,
    "INTERNAL_ERROR": True,
}

READ_TOOLS: tuple[str, ...] = (
    "query_resource",
    "check_quota",
    "query_project_members",
    "check_permission",
    "query_deployment",
    "query_operation_history",
)

WRITE_TOOLS: tuple[str, ...] = (
    "create_resource_request",
    "grant_permission",
    "create_change_request",
    "trigger_deploy",
)

ALL_TOOLS: tuple[str, ...] = READ_TOOLS + WRITE_TOOLS


class ToolMeta(BaseModel):
    tool: str
    duration_ms: int
    idempotency_key: str | None = None
    replayed: bool = False


class ToolErrorInfo(BaseModel):
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class ToolResponse(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    error: ToolErrorInfo | None = None
    meta: ToolMeta


class _ToolInput(BaseModel):
    """所有工具入参的公共约束：禁止未知字段，actor 必须是正整数。"""

    model_config = ConfigDict(extra="forbid")

    actor: int = Field(gt=0, description="声明用户 ID；服务端会与 actor_token 验签结果比对")
    actor_token: str = Field(
        min_length=16,
        max_length=4096,
        description="主应用签发的短时用户身份令牌；服务端独立验签，不信任 actor 参数",
    )


# ------------------------------ 资源管理 ------------------------------


class QueryResourceInput(_ToolInput):
    project_id: int | None = Field(default=None, gt=0)
    resource_type: ResourceTypeName | None = None
    status: ResourceStatusName | None = None
    min_cpu: float | None = Field(default=None, gt=0)
    min_memory_gb: float | None = Field(default=None, gt=0)
    limit: int = Field(default=20, ge=1, le=50)


class CheckQuotaInput(_ToolInput):
    project_id: int = Field(gt=0)
    resource_type: ResourceTypeName
    requested_cpu: float | None = Field(default=None, ge=0)
    requested_memory_gb: float | None = Field(default=None, ge=0)
    requested_count: int | None = Field(default=None, ge=0, le=20)


class CreateResourceRequestInput(_ToolInput):
    request_id: int = Field(gt=0, description="已审批通过的资源申请单 ID；服务端会独立核验审批状态")
    project_id: int = Field(gt=0)
    resource_type: ResourceTypeName
    cpu: float = Field(gt=0, le=128)
    memory_gb: float = Field(gt=0, le=1024)
    disk_gb: float = Field(default=100, gt=0, le=10000)
    count: int = Field(default=1, ge=1, le=5)
    env: EnvName
    zone: str | None = Field(
        default=None, min_length=3, max_length=16, pattern=ZONE_PATTERN
    )
    idempotency_key: str = Field(min_length=8, max_length=160)


# ------------------------------ 权限管理 ------------------------------


class QueryProjectMembersInput(_ToolInput):
    project_id: int = Field(gt=0)
    role: RoleName | None = None


class CheckPermissionInput(_ToolInput):
    project_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    permission_codes: list[PermissionCodeName] = Field(min_length=1, max_length=20)


class GrantPermissionInput(_ToolInput):
    request_id: int = Field(gt=0, description="已审批通过的权限申请单 ID；服务端会独立核验审批状态")
    project_id: int = Field(gt=0)
    user_id: int = Field(gt=0)
    codes: list[PermissionCodeName] = Field(min_length=1, max_length=20)
    expires_at: datetime | None = None
    idempotency_key: str = Field(min_length=8, max_length=160)


# ------------------------------ 部署管理 ------------------------------


class QueryDeploymentInput(_ToolInput):
    project_id: int | None = Field(default=None, gt=0)
    service_name: str | None = Field(default=None, min_length=1, max_length=64)
    env: EnvName | None = None


class CreateChangeRequestInput(_ToolInput):
    task_id: str = Field(
        min_length=8,
        max_length=64,
        description="所属任务 ID（UUID）；变更单必须挂在一次任务下，便于审批与追溯",
    )
    project_id: int = Field(gt=0)
    service_name: str = Field(min_length=1, max_length=64)
    env: EnvName
    version: str = Field(pattern=r"^v\d+\.\d+\.\d+$")
    rollback_version: str | None = Field(default=None, pattern=r"^v\d+\.\d+\.\d+$")
    reason: str = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=8, max_length=160)


class TriggerDeployInput(_ToolInput):
    project_id: int = Field(gt=0)
    service_name: str = Field(min_length=1, max_length=64)
    env: EnvName
    version: str = Field(pattern=r"^v\d+\.\d+\.\d+$")
    rollback_version: str | None = Field(default=None, pattern=r"^v\d+\.\d+\.\d+$")
    change_id: int = Field(gt=0)
    idempotency_key: str = Field(min_length=8, max_length=160)


# ------------------------------ 审计管理 ------------------------------


class QueryOperationHistoryInput(_ToolInput):
    task_id: str | None = Field(default=None, min_length=8, max_length=64)
    project_id: int | None = Field(default=None, gt=0)
    action: str | None = Field(default=None, min_length=1, max_length=64)
    created_from: datetime | None = None
    created_to: datetime | None = None
    limit: int = Field(default=20, ge=1, le=100)


TOOL_INPUT_MODELS: dict[str, type[BaseModel]] = {
    "query_resource": QueryResourceInput,
    "check_quota": CheckQuotaInput,
    "create_resource_request": CreateResourceRequestInput,
    "query_project_members": QueryProjectMembersInput,
    "check_permission": CheckPermissionInput,
    "grant_permission": GrantPermissionInput,
    "query_deployment": QueryDeploymentInput,
    "create_change_request": CreateChangeRequestInput,
    "trigger_deploy": TriggerDeployInput,
    "query_operation_history": QueryOperationHistoryInput,
}
