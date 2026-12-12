"""ORM 模型集合。导入本包即完成全部表的注册，Alembic 依赖此行为。"""

from __future__ import annotations

from app.db.models.access import Deployment, Permission
from app.db.models.audit import AuditLog
from app.db.models.projects import Project, ProjectMember
from app.db.models.resources import Resource, ResourceQuota
from app.db.models.users import User
from app.db.models.workflow import (
    Approval,
    Execution,
    OpRequest,
    Task,
    TaskEvent,
)

__all__ = [
    "Approval",
    "AuditLog",
    "Deployment",
    "Execution",
    "OpRequest",
    "Permission",
    "Project",
    "ProjectMember",
    "Resource",
    "ResourceQuota",
    "Task",
    "TaskEvent",
    "User",
]
