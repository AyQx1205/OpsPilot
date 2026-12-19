"""只读查询接口的响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.db.models.enums import (
    DeploymentStatus,
    PermissionStatus,
    ProjectEnv,
    ResourceStatus,
    ResourceType,
    UserRole,
)


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    display_name: str
    # 只对本人显示；其他用户一律为 None
    email: str | None = None
    department: str | None = None
    is_active: bool


class ProjectRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    name: str
    env: ProjectEnv
    owner_id: int


class MemberRead(BaseModel):
    user_id: int
    username: str
    display_name: str
    role: UserRole
    joined_at: datetime


class ResourceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    project_id: int | None = None
    type: ResourceType
    spec: dict[str, Any]
    status: ResourceStatus


class QuotaRead(BaseModel):
    """配额余量视图：limit / used / remaining 三段，便于策略引擎与人工核对。"""

    resource_type: ResourceType
    cpu_limit: float
    memory_limit_gb: float
    max_count: int
    used_cpu: float
    used_memory_gb: float
    used_count: int
    remaining_cpu: float
    remaining_memory_gb: float
    remaining_count: int


class PermissionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    user_id: int
    permission_code: str
    status: PermissionStatus
    granted_by: int | None = None
    granted_at: datetime
    expires_at: datetime | None = None


class DeploymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    service_name: str
    env: ProjectEnv
    current_version: str
    available_versions: list[Any]
    status: DeploymentStatus
    last_deployed_at: datetime | None = None


class SeedResponse(BaseModel):
    created: dict[str, int]


class ResetResponse(BaseModel):
    deleted: dict[str, int]
