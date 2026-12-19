"""审批状态增加 cancelled（任务失败时的系统终结）。

OPS-004-R1：任务终态收尾时，仍为 pending 的审批必须被系统终结，不能留下 pending。
使用独立状态 `cancelled` 与“超时 expired”“用户拒绝 rejected”区分来源。

Revision ID: b3e9f1c5d7a2
Revises: f7c2a9e4b1d8
Create Date: 2026-12-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3e9f1c5d7a2"
down_revision: str | None = "f7c2a9e4b1d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPROVAL_STATUS_CONSTRAINT = "approval_status"
_STATUSES = ("pending", "approved", "rejected", "expired", "cancelled")


def _drop_constraint() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE c record;
            BEGIN
                FOR c IN
                    SELECT conname FROM pg_constraint
                    WHERE conrelid = 'approvals'::regclass
                      AND contype = 'c'
                      AND conname LIKE 'approval_status%'
                LOOP
                    EXECUTE format('ALTER TABLE approvals DROP CONSTRAINT %I', c.conname);
                END LOOP;
            END $$;
            """
        )
    )


def _create_constraint(statuses: Sequence[str]) -> None:
    values = ", ".join(f"'{item}'" for item in statuses)
    op.create_check_constraint(
        APPROVAL_STATUS_CONSTRAINT,
        "approvals",
        f"status IN ({values})",
    )


def upgrade() -> None:
    _drop_constraint()
    _create_constraint(_STATUSES)


def downgrade() -> None:
    cancelled = op.get_bind().execute(
        sa.text("SELECT count(*) FROM approvals WHERE status = 'cancelled'")
    ).scalar_one()
    if cancelled:
        raise RuntimeError(
            "存在 status='cancelled' 的审批记录，拒绝降级；请先人工核对并处理"
        )
    _drop_constraint()
    _create_constraint(("pending", "approved", "rejected", "expired"))
