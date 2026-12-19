"""模拟业务系统的种子数据（幂等）与流程数据重置。

设计约束：
1. 所有取值必须是确定性的（不允许依赖"当前时间"），否则重复执行会持续改写数据。
2. 按自然键 upsert，第二次执行必须零新增。
3. 重置只清流程域与审计域，主数据（用户/项目/成员/配额/资源/权限/部署）保留。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import CursorResult, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.access import Deployment, Permission
from app.db.models.enums import (
    DeploymentStatus,
    PermissionStatus,
    ProjectEnv,
    ResourceStatus,
    ResourceType,
    UserRole,
)
from app.db.models.projects import Project, ProjectMember
from app.db.models.resources import Resource, ResourceQuota
from app.db.models.users import User

FUTURE_EXPIRY = datetime(2099, 1, 1, tzinfo=UTC)
PAST_EXPIRY = datetime(2025, 1, 1, tzinfo=UTC)
SEED_DEPLOYED_AT = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

# (username, display_name, email, department)
USERS: tuple[tuple[str, str, str, str], ...] = (
    ("alice", "Alice Chen", "alice@example.com", "平台工程"),
    ("bob", "Bob Liu", "bob@example.com", "交易研发"),
    ("carol", "Carol Wu", "carol@example.com", "交易研发"),
    ("dave", "Dave Sun", "dave@example.com", "数据平台"),
    ("erin", "Erin Zhao", "erin@example.com", "支付研发"),
    ("frank", "Frank Ma", "frank@example.com", "测试工程"),
    ("grace", "Grace He", "grace@example.com", "支付研发"),
    ("henry", "Henry Xu", "henry@example.com", "运维"),
)

# (code, name, env, owner_username)
PROJECTS: tuple[tuple[str, str, ProjectEnv, str], ...] = (
    ("proj-a", "项目 A", ProjectEnv.STAGING, "alice"),
    ("proj-b", "项目 B", ProjectEnv.STAGING, "alice"),
    ("proj-c", "项目 C", ProjectEnv.PROD, "alice"),
)

# (project_code, username, role)
MEMBERS: tuple[tuple[str, str, UserRole], ...] = (
    ("proj-a", "alice", UserRole.OWNER),
    ("proj-a", "bob", UserRole.DEVELOPER),
    ("proj-a", "carol", UserRole.DEVELOPER),
    ("proj-a", "dave", UserRole.VIEWER),
    ("proj-b", "alice", UserRole.OWNER),
    ("proj-b", "bob", UserRole.MAINTAINER),
    ("proj-b", "erin", UserRole.DEVELOPER),
    ("proj-b", "frank", UserRole.VIEWER),
    ("proj-c", "alice", UserRole.OWNER),
    ("proj-c", "bob", UserRole.MAINTAINER),
    ("proj-c", "grace", UserRole.DEVELOPER),
    ("proj-c", "henry", UserRole.VIEWER),
)

# (project_code, resource_type, cpu_limit, memory_limit_gb, max_count)
QUOTAS: tuple[tuple[str, ResourceType, int, int, int], ...] = (
    ("proj-a", ResourceType.VM, 16, 32, 8),
    ("proj-a", ResourceType.DB, 8, 32, 4),
    ("proj-a", ResourceType.K8S_NS, 8, 16, 4),
    ("proj-b", ResourceType.VM, 8, 16, 4),
    ("proj-b", ResourceType.DB, 4, 16, 2),
    ("proj-c", ResourceType.VM, 32, 64, 16),
    ("proj-c", ResourceType.DB, 16, 64, 8),
    ("proj-c", ResourceType.K8S_NS, 16, 32, 8),
)

# (code, type, spec, status, project_code | None)
RESOURCES: tuple[tuple[str, ResourceType, dict[str, Any], ResourceStatus, str | None], ...] = (
    ("vm-stg-0001", ResourceType.VM, {"cpu": 4, "memory_gb": 8, "disk_gb": 100, "zone": "stg-1"}, ResourceStatus.ALLOCATED, "proj-a"),
    ("vm-stg-0002", ResourceType.VM, {"cpu": 4, "memory_gb": 8, "disk_gb": 100, "zone": "stg-1"}, ResourceStatus.ALLOCATED, "proj-a"),
    ("vm-stg-0003", ResourceType.VM, {"cpu": 4, "memory_gb": 8, "disk_gb": 100, "zone": "stg-1"}, ResourceStatus.ALLOCATED, "proj-b"),
    ("vm-stg-0004", ResourceType.VM, {"cpu": 4, "memory_gb": 8, "disk_gb": 100, "zone": "stg-2"}, ResourceStatus.AVAILABLE, None),
    ("vm-stg-0005", ResourceType.VM, {"cpu": 4, "memory_gb": 8, "disk_gb": 100, "zone": "stg-2"}, ResourceStatus.AVAILABLE, None),
    ("vm-stg-0006", ResourceType.VM, {"cpu": 8, "memory_gb": 16, "disk_gb": 200, "zone": "stg-2"}, ResourceStatus.AVAILABLE, None),
    ("vm-stg-0007", ResourceType.VM, {"cpu": 8, "memory_gb": 16, "disk_gb": 200, "zone": "stg-2"}, ResourceStatus.AVAILABLE, None),
    ("vm-stg-0008", ResourceType.VM, {"cpu": 2, "memory_gb": 4, "disk_gb": 50, "zone": "stg-1"}, ResourceStatus.MAINTENANCE, None),
    ("db-stg-0001", ResourceType.DB, {"cpu": 4, "memory_gb": 16, "disk_gb": 500, "zone": "stg-1", "engine": "postgresql"}, ResourceStatus.ALLOCATED, "proj-a"),
    ("db-stg-0002", ResourceType.DB, {"cpu": 4, "memory_gb": 16, "disk_gb": 500, "zone": "stg-1", "engine": "postgresql"}, ResourceStatus.AVAILABLE, None),
    ("db-stg-0003", ResourceType.DB, {"cpu": 8, "memory_gb": 32, "disk_gb": 1000, "zone": "stg-2", "engine": "postgresql"}, ResourceStatus.AVAILABLE, None),
    ("db-stg-0004", ResourceType.DB, {"cpu": 2, "memory_gb": 8, "disk_gb": 200, "zone": "stg-2", "engine": "redis"}, ResourceStatus.AVAILABLE, None),
    ("k8s-stg-0001", ResourceType.K8S_NS, {"cpu": 2, "memory_gb": 4, "disk_gb": 20, "zone": "stg-1"}, ResourceStatus.AVAILABLE, None),
    ("k8s-stg-0002", ResourceType.K8S_NS, {"cpu": 2, "memory_gb": 4, "disk_gb": 20, "zone": "stg-1"}, ResourceStatus.AVAILABLE, None),
    ("k8s-stg-0003", ResourceType.K8S_NS, {"cpu": 4, "memory_gb": 8, "disk_gb": 40, "zone": "stg-2"}, ResourceStatus.AVAILABLE, None),
    ("k8s-stg-0004", ResourceType.K8S_NS, {"cpu": 4, "memory_gb": 8, "disk_gb": 40, "zone": "stg-2"}, ResourceStatus.RETIRED, None),
    ("vm-prd-0001", ResourceType.VM, {"cpu": 8, "memory_gb": 32, "disk_gb": 500, "zone": "prd-1"}, ResourceStatus.ALLOCATED, "proj-c"),
    ("vm-prd-0002", ResourceType.VM, {"cpu": 8, "memory_gb": 32, "disk_gb": 500, "zone": "prd-1"}, ResourceStatus.AVAILABLE, None),
    ("db-prd-0001", ResourceType.DB, {"cpu": 16, "memory_gb": 64, "disk_gb": 2000, "zone": "prd-1", "engine": "postgresql"}, ResourceStatus.AVAILABLE, None),
    ("k8s-prd-0001", ResourceType.K8S_NS, {"cpu": 8, "memory_gb": 16, "disk_gb": 100, "zone": "prd-1"}, ResourceStatus.AVAILABLE, None),
)

# (project_code, service_name, env, current_version, available_versions)
DEPLOYMENTS: tuple[tuple[str, str, ProjectEnv, str, tuple[str, ...]], ...] = (
    ("proj-a", "order-service", ProjectEnv.STAGING, "v1.4.1", ("v1.3.9", "v1.4.0", "v1.4.1", "v1.4.2")),
    ("proj-a", "user-service", ProjectEnv.STAGING, "v2.0.0", ("v1.9.8", "v2.0.0", "v2.1.0")),
    ("proj-b", "order-service", ProjectEnv.STAGING, "v1.3.9", ("v1.3.8", "v1.3.9", "v1.4.2")),
    ("proj-b", "payment-service", ProjectEnv.STAGING, "v0.9.1", ("v0.9.0", "v0.9.1", "v0.9.2")),
    ("proj-c", "order-service", ProjectEnv.PROD, "v1.4.1", ("v1.4.0", "v1.4.1")),
    ("proj-c", "payment-service", ProjectEnv.PROD, "v0.9.3", ("v0.9.2", "v0.9.3")),
)

# (project_code, username, permission_code, status, expires_at)
PERMISSIONS: tuple[tuple[str, str, str, PermissionStatus, datetime | None], ...] = (
    ("proj-a", "bob", "resource.request", PermissionStatus.ACTIVE, None),
    ("proj-a", "carol", "resource.access", PermissionStatus.ACTIVE, FUTURE_EXPIRY),
    ("proj-b", "dave", "deploy.trigger", PermissionStatus.EXPIRED, PAST_EXPIRY),
    ("proj-c", "alice", "deploy.trigger", PermissionStatus.ACTIVE, None),
    ("proj-c", "bob", "deploy.request", PermissionStatus.ACTIVE, FUTURE_EXPIRY),
)

WORKFLOW_TABLES: tuple[str, ...] = (
    "executions",
    "approvals",
    "op_requests",
    "task_events",
    "tasks",
)


@dataclass(frozen=True, slots=True)
class SeedResult:
    users: int
    projects: int
    members: int
    quotas: int
    resources: int
    deployments: int
    permissions: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ResetResult:
    executions: int
    approvals: int
    op_requests: int
    task_events: int
    tasks: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


async def _upsert[ModelT](
    session: AsyncSession,
    model: type[ModelT],
    match: dict[str, Any],
    values: dict[str, Any],
) -> tuple[ModelT, bool]:
    """按自然键插入或更新，返回 (对象, 是否新建)。"""
    obj = await session.scalar(select(model).filter_by(**match).limit(1))
    if obj is None:
        created = model(**match, **values)
        session.add(created)
        await session.flush()
        return created, True
    for field, value in values.items():
        if getattr(obj, field) != value:
            setattr(obj, field, value)
    await session.flush()
    return obj, False


async def seed_all(session: AsyncSession) -> SeedResult:
    counters = dict.fromkeys(SeedResult.__dataclass_fields__, 0)

    users: dict[str, User] = {}
    for username, display_name, email, department in USERS:
        user, created = await _upsert(
            session,
            User,
            {"username": username},
            {
                "display_name": display_name,
                "email": email,
                "department": department,
                "is_active": True,
            },
        )
        users[username] = user
        counters["users"] += int(created)

    projects: dict[str, Project] = {}
    for project_code, project_name, project_env, owner_name in PROJECTS:
        project, created = await _upsert(
            session,
            Project,
            {"code": project_code},
            {"name": project_name, "env": project_env, "owner_id": users[owner_name].id},
        )
        projects[project_code] = project
        counters["projects"] += int(created)

    for project_code, member_name, member_role in MEMBERS:
        _, created = await _upsert(
            session,
            ProjectMember,
            {"project_id": projects[project_code].id, "user_id": users[member_name].id},
            {"role": member_role},
        )
        counters["members"] += int(created)

    for project_code, quota_type, cpu_limit, memory_limit, max_count in QUOTAS:
        _, created = await _upsert(
            session,
            ResourceQuota,
            {"project_id": projects[project_code].id, "resource_type": quota_type},
            {
                "cpu_limit": Decimal(str(cpu_limit)),
                "memory_limit_gb": Decimal(str(memory_limit)),
                "max_count": max_count,
            },
        )
        counters["quotas"] += int(created)

    for resource_code, resource_type, resource_spec, resource_status, owner_project in RESOURCES:
        _, created = await _upsert(
            session,
            Resource,
            {"code": resource_code},
            {
                "type": resource_type,
                "spec": dict(resource_spec),
                "status": resource_status,
                "project_id": projects[owner_project].id if owner_project else None,
            },
        )
        counters["resources"] += int(created)

    for project_code, service_name, deploy_env, deploy_version, deploy_versions in DEPLOYMENTS:
        _, created = await _upsert(
            session,
            Deployment,
            {
                "project_id": projects[project_code].id,
                "service_name": service_name,
                "env": deploy_env,
            },
            {
                "current_version": deploy_version,
                "available_versions": list(deploy_versions),
                "status": DeploymentStatus.SUCCESS,
                "last_deployed_at": SEED_DEPLOYED_AT,
            },
        )
        counters["deployments"] += int(created)

    for project_code, grantee, permission_code, perm_status, expires_at in PERMISSIONS:
        _, created = await _upsert(
            session,
            Permission,
            {
                "project_id": projects[project_code].id,
                "user_id": users[grantee].id,
                "permission_code": permission_code,
            },
            {
                "status": perm_status,
                "expires_at": expires_at,
                "granted_by": users["alice"].id,
            },
        )
        counters["permissions"] += int(created)

    return SeedResult(**counters)


async def reset_workflow_data(session: AsyncSession) -> ResetResult:
    """清空流程域，保留审计域。

    先解除 permissions.request_id 引用，避免外键阻止删除；
    使用 DELETE 而非 TRUNCATE，防止 CASCADE 连带清掉主数据；
    audit_logs 是 append-only 证据，永不在此删除。
    """
    await session.execute(
        text("UPDATE permissions SET request_id = NULL WHERE request_id IS NOT NULL")
    )
    counts: dict[str, int] = {}
    for table in WORKFLOW_TABLES:
        result = await session.execute(text(f"DELETE FROM {table}"))
        counts[table] = int(cast("CursorResult[Any]", result).rowcount or 0)
    return ResetResult(**counts)
