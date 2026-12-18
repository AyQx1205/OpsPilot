"""为 op_requests 增加业务唯一索引。

业务唯一键：(task_id, type, payload_hash)
- 同一任务、同一类型、同一规范化 payload 只允许一条申请单，与状态无关；
- 重新发起相同操作必须创建新任务。

迁移策略：
1. 先诊断历史重复数据；存在重复时不删除、不合并、不修改任何业务记录，
   直接抛错中止迁移，并输出 task_id/type/payload_hash/记录 ID；
2. 人工清理重复记录后重新执行 `alembic upgrade head`；
3. 无重复时创建唯一索引。

Revision ID: b7c3e9d1a240
Revises: 4f8a2c1d9e70
Create Date: 2026-12-13
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7c3e9d1a240"
down_revision: str | None = "4f8a2c1d9e70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "uq_op_request_task_type_payload"


def _duplicate_rows() -> list[sa.Row]:
    bind = op.get_bind()
    return list(
        bind.execute(
            sa.text(
                """
                SELECT task_id,
                       type,
                       payload_hash,
                       array_agg(id ORDER BY id) AS record_ids,
                       count(*) AS duplicate_count
                FROM op_requests
                GROUP BY task_id, type, payload_hash
                HAVING count(*) > 1
                ORDER BY task_id, type, payload_hash
                """
            )
        ).all()
    )


def upgrade() -> None:
    duplicates = _duplicate_rows()
    if duplicates:
        lines = [
            "发现违反业务唯一键 (task_id, type, payload_hash) 的历史申请单，迁移中止。"
        ]
        for row in duplicates:
            lines.append(
                f"  task_id={row.task_id} type={row.type} "
                f"payload_hash={row.payload_hash} record_ids={list(row.record_ids)} "
                f"duplicate_count={row.duplicate_count}"
            )
        lines.extend(
            [
                "处理建议：",
                "  1) 人工确认每组重复记录中应保留的业务申请；",
                "  2) 删除或归档其余记录（不自动删除/合并/修改业务数据）；",
                "  3) 重新执行 alembic upgrade head。",
            ]
        )
        raise RuntimeError("\n".join(lines))

    op.create_index(
        INDEX_NAME,
        "op_requests",
        ["task_id", "type", "payload_hash"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="op_requests")
