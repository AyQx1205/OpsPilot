"""给 project_members.user_id 增加单列索引。

Revision ID: 4f8a2c1d9e70
Revises: afed2049463b
Create Date: 2026-12-13
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "4f8a2c1d9e70"
down_revision: str | None = "afed2049463b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_project_members_user_id", "project_members", ["user_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_project_members_user_id", table_name="project_members")
