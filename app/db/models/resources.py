"""模拟资源池与项目配额。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Index, Numeric, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, BigIntPrimaryKeyMixin, TimestampMixin
from app.db.models.enums import ResourceStatus, ResourceType, enum_column


class Resource(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    """资源实例。project_id 为空表示尚未分配。"""

    __tablename__ = "resources"
    __table_args__ = (
        Index("ix_resources_status_type", "status", "type"),
        Index("ix_resources_project", "project_id"),
    )

    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("projects.id"))
    type: Mapped[ResourceType] = mapped_column(
        enum_column(ResourceType, "resource_type"), nullable=False
    )
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[ResourceStatus] = mapped_column(
        enum_column(ResourceStatus, "resource_status"),
        nullable=False,
        server_default=text("'available'"),
    )


class ResourceQuota(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    """项目配额上限。已用量不落库，由 quota_service 实时聚合资源表。"""

    __tablename__ = "resource_quotas"
    __table_args__ = (
        UniqueConstraint("project_id", "resource_type", name="uq_quota_project_type"),
    )

    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    resource_type: Mapped[ResourceType] = mapped_column(
        enum_column(ResourceType, "quota_resource_type"), nullable=False
    )
    cpu_limit: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    memory_limit_gb: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    max_count: Mapped[int] = mapped_column(nullable=False, default=10)
