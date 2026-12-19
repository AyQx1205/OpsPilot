"""users 增加 OIDC 主体映射列 external_subject。

背景：REST 认证从“可信头 X-User-Id”切换为 OIDC JWT 资源服务器后，令牌里的
`sub` 需要一个稳定的本地映射。该列为可空（开发态用户不需要绑定），非空时
全局唯一；不按 username/email 自动匹配，也不自动建用户。

Revision ID: e3b8c1f4a2d7
Revises: d1e5f7a9c2b4
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3b8c1f4a2d7"
down_revision: str | None = "d1e5f7a9c2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMN = "external_subject"
INDEX = "uq_users_external_subject"


def upgrade() -> None:
    op.add_column("users", sa.Column(COLUMN, sa.String(length=255), nullable=True))
    # 唯一索引天然允许多个 NULL；使用唯一索引而不是约束便于显式 drop_index
    op.create_index(INDEX, "users", [COLUMN], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="users")
    op.drop_column("users", COLUMN)
