"""权限授予关系与部署记录（模拟权限系统 / 部署系统）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, BigIntPrimaryKeyMixin, TimestampMixin
from app.db.models.enums import (
    DeploymentStatus,
    PermissionStatus,
    ProjectEnv,
    enum_column,
)


class Permission(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    """一条授权记录。活跃态唯一，防止同一权限码重复授予。"""

    __tablename__ = "permissions"
    __table_args__ = (
        Index(
            "uq_permission_active",
            "project_id",
            "user_id",
            "permission_code",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_permissions_user_project", "user_id", "project_id"),
    )

    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    permission_code: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[PermissionStatus] = mapped_column(
        enum_column(PermissionStatus, "permission_status"),
        nullable=False,
        server_default=text("'active'"),
    )
    granted_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"))
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("op_requests.id"))


class Deployment(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    """服务在某个环境下的部署状态，同时充当"已构建版本"清单。"""

    __tablename__ = "deployments"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "service_name", "env", name="uq_deployment_project_service_env"
        ),
        Index("ix_deployments_project_env", "project_id", "env"),
    )

    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    service_name: Mapped[str] = mapped_column(String(64), nullable=False)
    env: Mapped[ProjectEnv] = mapped_column(enum_column(ProjectEnv, "deployment_env"), nullable=False)
    current_version: Mapped[str] = mapped_column(String(64), nullable=False)
    available_versions: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    status: Mapped[DeploymentStatus] = mapped_column(
        enum_column(DeploymentStatus, "deployment_status"),
        nullable=False,
        server_default=text("'idle'"),
    )
    last_deployed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_change_request_id: Mapped[int | None] = mapped_column(BigInteger)
