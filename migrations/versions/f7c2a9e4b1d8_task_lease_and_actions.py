"""任务执行租约、持久 action 与执行状态 unknown。

OPS-004：
1. `tasks` 增加 lease_owner / lease_token / lease_expires_at（执行租约与 fencing）；
2. `tasks` 增加 action / action_version / clarify_token / clarify_input（持久动作协议）；
3. `executions` 增加 lease_token 并允许 status='unknown'（结果不确定，可能已产生副作用）；
4. 回填历史 queued/running 任务为 action='run'、action_version=1。

down grade 遇到 unknown 执行记录会中止，不静默改写已发生的“不确定”结果。

Revision ID: f7c2a9e4b1d8
Revises: e3b8c1f4a2d7
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f7c2a9e4b1d8"
down_revision: str | None = "e3b8c1f4a2d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXECUTION_STATUS_CONSTRAINT = "execution_status"
_EXECUTION_STATUSES_WITH_UNKNOWN = (
    "running",
    "succeeded",
    "failed",
    "skipped",
    "unknown",
)


def _drop_execution_status_constraint() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            DECLARE c record;
            BEGIN
                FOR c IN
                    SELECT conname FROM pg_constraint
                    WHERE conrelid = 'executions'::regclass
                      AND contype = 'c'
                      AND conname LIKE 'execution_status%'
                LOOP
                    EXECUTE format('ALTER TABLE executions DROP CONSTRAINT %I', c.conname);
                END LOOP;
            END $$;
            """
        )
    )


def _create_execution_status_constraint(statuses: Sequence[str]) -> None:
    values = ", ".join(f"'{item}'" for item in statuses)
    op.create_check_constraint(
        EXECUTION_STATUS_CONSTRAINT,
        "executions",
        f"status IN ({values})",
    )


def upgrade() -> None:
    op.add_column("tasks", sa.Column("lease_owner", sa.String(length=64), nullable=True))
    op.add_column("tasks", sa.Column("lease_token", sa.String(length=64), nullable=True))
    op.add_column(
        "tasks",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "action",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'idle'"),
        ),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "action_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column("tasks", sa.Column("clarify_token", sa.String(length=64), nullable=True))
    op.add_column(
        "tasks",
        sa.Column("clarify_input", JSONB(), nullable=True),
    )
    op.create_index("ix_tasks_lease_expires", "tasks", ["lease_expires_at"], unique=False)

    op.add_column(
        "executions", sa.Column("lease_token", sa.String(length=64), nullable=True)
    )

    _drop_execution_status_constraint()
    _create_execution_status_constraint(_EXECUTION_STATUSES_WITH_UNKNOWN)

    # 回填历史未完成任务：按初始 run 处理，等待恢复扫描/重新投递
    op.execute(
        sa.text(
            "UPDATE tasks SET action = 'run', action_version = 1 "
            "WHERE status IN ('queued', 'running')"
        )
    )


def downgrade() -> None:
    unknown = op.get_bind().execute(
        sa.text("SELECT count(*) FROM executions WHERE status = 'unknown'")
    ).scalar_one()
    if unknown:
        raise RuntimeError(
            "存在 status='unknown' 的执行记录，结果不确定，拒绝降级；"
            "请先人工核对并处理这些记录"
        )

    _drop_execution_status_constraint()
    _create_execution_status_constraint(
        ("running", "succeeded", "failed", "skipped")
    )

    op.drop_column("executions", "lease_token")
    op.drop_index("ix_tasks_lease_expires", table_name="tasks")
    op.drop_column("tasks", "clarify_input")
    op.drop_column("tasks", "clarify_token")
    op.drop_column("tasks", "action_version")
    op.drop_column("tasks", "action")
    op.drop_column("tasks", "lease_expires_at")
    op.drop_column("tasks", "lease_token")
    op.drop_column("tasks", "lease_owner")
