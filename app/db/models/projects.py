"""项目与项目成员。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, BigIntPrimaryKeyMixin, TimestampMixin
from app.db.models.enums import ProjectEnv, UserRole, enum_column


class Project(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "projects"

    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    env: Mapped[ProjectEnv] = mapped_column(enum_column(ProjectEnv, "project_env"), nullable=False)
    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)


class ProjectMember(BigIntPrimaryKeyMixin, Base):
    """项目成员关系，决定可申请的资源上限与可授予的权限码。"""

    __tablename__ = "project_members"
    __table_args__ = (
        UniqueConstraint("project_id", "user_id", name="uq_member_project_user"),
        # 热路径按 user_id 反查"我参与了哪些项目"，需要单列索引
        Index("ix_project_members_user_id", "user_id"),
    )

    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    role: Mapped[UserRole] = mapped_column(enum_column(UserRole, "member_role"), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
