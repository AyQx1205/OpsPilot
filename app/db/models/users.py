"""用户主数据。"""

from __future__ import annotations

from sqlalchemy import Boolean, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, BigIntPrimaryKeyMixin, TimestampMixin


class User(BigIntPrimaryKeyMixin, TimestampMixin, Base):
    """平台用户，也是模拟权限系统里的账号来源。"""

    __tablename__ = "users"
    __table_args__ = (
        # 与 e3b8c1f4a2d7 创建的唯一索引保持同一 metadata 表示。
        Index("uq_users_external_subject", "external_subject", unique=True),
    )

    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    email: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    department: Mapped[str | None] = mapped_column(String(64))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # OIDC JWT 的 sub 映射；可空（开发态用户不需要），非空时全局唯一
    external_subject: Mapped[str | None] = mapped_column(String(255))
