"""历史任务数据修复：running/waiting_input/queued/terminal 的状态机语义。

OPS-004 引入租约与持久 action 后，历史数据可能停在旧语义：

- 历史 `running`：没有租约也没有 action，必须回退为 `queued`（action=run、version=1），
  否则恢复扫描无法认领，任务永久卡住；
- 历史 `waiting_input`：缺少一次性 clarify token，用户无法补充参数；补齐
  `clarify_token` 与 `pending.resume_token`；
- 历史 `queued`：补齐 action/version；
- 终态与 `waiting_approval`：清理残留租约，终态 action 置 idle，不改变审批语义。

本迁移只改数据、不删列；downgrade 不做有损反向改写（旧状态无法可靠还原）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4f7a2c9e6b1"
down_revision: str | None = "b3e9f1c5d7a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1) 历史 running：回退 queued 并清空租约；保留已有非 idle 动作（新一轮数据）
    op.execute(
        sa.text(
            """
            UPDATE tasks
               SET status = 'queued',
                   lease_owner = NULL,
                   lease_token = NULL,
                   lease_expires_at = NULL,
                   action = CASE
                       WHEN action IS NULL OR action = 'idle' OR action_version = 0
                       THEN 'run' ELSE action END,
                   action_version = CASE
                       WHEN action IS NULL OR action = 'idle' OR action_version = 0
                       THEN 1 ELSE action_version END
             WHERE status = 'running'
            """
        )
    )

    # 2) 历史 queued：补齐 run/1，清空可能的残留租约
    op.execute(
        sa.text(
            """
            UPDATE tasks
               SET action = 'run',
                   action_version = 1,
                   lease_owner = NULL,
                   lease_token = NULL,
                   lease_expires_at = NULL
             WHERE status = 'queued'
               AND (action IS NULL OR action = 'idle' OR action_version = 0)
            """
        )
    )

    # 3) waiting_input：每行生成唯一 token，并同步到 pending.resume_token/round
    op.execute(
        sa.text(
            """
            UPDATE tasks
               SET clarify_token = md5(random()::text || id::text || clock_timestamp()::text)
             WHERE status = 'waiting_input'
               AND clarify_token IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE tasks
               SET pending = jsonb_set(
                       jsonb_set(
                           jsonb_set(
                               COALESCE(pending, '{}'::jsonb),
                               '{type}', '"clarify"', true
                           ),
                           '{resume_token}', to_jsonb(clarify_token), true
                       ),
                       '{round}',
                       to_jsonb(COALESCE((pending->>'round')::int, 1)),
                       true
                   ),
                   action = 'idle',
                   lease_owner = NULL,
                   lease_token = NULL,
                   lease_expires_at = NULL
             WHERE status = 'waiting_input'
            """
        )
    )

    # 4) waiting_approval：只清理残留租约，保持等待审批语义
    op.execute(
        sa.text(
            """
            UPDATE tasks
               SET action = 'idle',
                   lease_owner = NULL,
                   lease_token = NULL,
                   lease_expires_at = NULL
             WHERE status = 'waiting_approval'
            """
        )
    )

    # 5) 终态：清理残留租约，动作归 idle（不改变终态本身）
    op.execute(
        sa.text(
            """
            UPDATE tasks
               SET action = 'idle',
                   lease_owner = NULL,
                   lease_token = NULL,
                   lease_expires_at = NULL
             WHERE status IN ('succeeded', 'failed', 'cancelled')
            """
        )
    )


def downgrade() -> None:
    """数据修复不可逆：保持现状，不回退状态机语义。"""
