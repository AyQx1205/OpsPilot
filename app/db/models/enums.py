"""数据库枚举定义与列类型工厂。

统一用 VARCHAR + CHECK 约束（`native_enum=False`），避免 PostgreSQL 原生 enum
在增删取值时必须 ALTER TYPE 的迁移成本。
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Enum as SAEnum


class UserRole(StrEnum):
    OWNER = "owner"
    MAINTAINER = "maintainer"
    DEVELOPER = "developer"
    VIEWER = "viewer"


class ProjectEnv(StrEnum):
    STAGING = "staging"
    PROD = "prod"


class ResourceType(StrEnum):
    VM = "vm"
    DB = "db"
    K8S_NS = "k8s_ns"


class ResourceStatus(StrEnum):
    AVAILABLE = "available"
    ALLOCATED = "allocated"
    MAINTENANCE = "maintenance"
    RETIRED = "retired"


class PermissionStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


class DeploymentStatus(StrEnum):
    IDLE = "idle"
    DEPLOYING = "deploying"
    SUCCESS = "success"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskEventType(StrEnum):
    NODE_ENTER = "node_enter"
    NODE_EXIT = "node_exit"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    INTERRUPT = "interrupt"
    RESUME = "resume"
    ERROR = "error"
    DONE = "done"


class RequestType(StrEnum):
    RESOURCE = "resource"
    PERMISSION = "permission"
    DEPLOY = "deploy"


class RequestStatus(StrEnum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTING = "executing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    # 任务失败/取消导致审批被系统终结（非用户决定）
    CANCELLED = "cancelled"


class ExecutionStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    # 传输/超时等结果不确定：可能已产生副作用，不能当作 failed，也不能当作 succeeded
    UNKNOWN = "unknown"


class ActorType(StrEnum):
    USER = "user"
    AGENT = "agent"
    SYSTEM = "system"


def enum_column(enum_cls: type[StrEnum], name: str) -> SAEnum:
    """生成 VARCHAR(32) + CHECK 约束的枚举列类型。

    同一枚举在不同表使用时必须各自调用一次，SQLAlchemy 不允许复用同一类型实例。
    """
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        length=32,
        create_constraint=True,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )
