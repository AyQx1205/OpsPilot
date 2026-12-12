"""仓储层。每个聚合根一个仓储，只做数据访问，不含业务判定。"""

from __future__ import annotations

from app.db.repositories.base import BaseRepository, fetch_page
from app.db.repositories.deployments import DeploymentRepository
from app.db.repositories.permissions import PermissionRepository
from app.db.repositories.projects import MemberRepository, ProjectRepository
from app.db.repositories.resources import QuotaRepository, ResourceRepository
from app.db.repositories.users import UserRepository

__all__ = [
    "BaseRepository",
    "DeploymentRepository",
    "MemberRepository",
    "PermissionRepository",
    "ProjectRepository",
    "QuotaRepository",
    "ResourceRepository",
    "UserRepository",
    "fetch_page",
]
