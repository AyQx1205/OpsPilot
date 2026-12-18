"""规范化历史权限申请 payload 与业务指纹。

背景：`PermissionPayload.codes` 是无序权限集合，旧数据可能保留调用方传入的
顺序或重复项，导致相同权限集合得到不同 `payload_hash`。本迁移：

1. 读取全部 `type='permission'` 的 op_requests；
2. 对 codes 做 strip、去重、排序，重算规范化 payload 哈希；
3. 若规范化后出现同一任务内的业务键冲突，输出诊断并中止，不修改任何数据；
4. 无冲突时更新 `payload` 与 `payload_hash`。

降级为 no-op：原始顺序信息已被规范化覆盖，无法可靠还原；这是向前修复的数据迁移。

Revision ID: d1e5f7a9c2b4
Revises: b7c3e9d1a240
Create Date: 2026-12-13
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "d1e5f7a9c2b4"
down_revision: str | None = "b7c3e9d1a240"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def upgrade() -> None:
    bind = op.get_bind()
    rows = list(
        bind.execute(
            sa.text(
                "SELECT id, task_id, payload, payload_hash "
                "FROM op_requests WHERE type = 'permission' ORDER BY id"
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        return

    invalid: list[int] = []
    prepared: list[tuple[int, str, dict[str, Any], str]] = []
    groups: dict[tuple[str, str], list[int]] = {}

    for row in rows:
        request_id = int(row["id"])
        task_id = str(row["task_id"])
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        codes_raw = payload.get("codes") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or not isinstance(codes_raw, list)
            or not codes_raw
            or any(not isinstance(code, str) for code in codes_raw)
        ):
            invalid.append(request_id)
            continue
        codes = sorted({code.strip() for code in codes_raw if code.strip()})
        if not codes:
            invalid.append(request_id)
            continue
        normalized = {**payload, "codes": codes}
        new_hash = _payload_hash(normalized)
        prepared.append((request_id, task_id, normalized, new_hash))
        groups.setdefault((task_id, new_hash), []).append(request_id)

    if invalid:
        raise RuntimeError(
            "存在无法规范化的权限申请 payload（codes 缺失、为空或包含非字符串），"
            f"迁移中止，未修改任何数据。record_ids={sorted(invalid)}"
        )

    collisions = {
        key: ids for key, ids in groups.items() if len(ids) > 1
    }
    if collisions:
        lines = [
            "权限申请规范化后出现业务键冲突 (task_id, type, payload_hash)，迁移中止。",
        ]
        for (task_id, payload_hash), ids in sorted(collisions.items()):
            lines.append(
                f"  task_id={task_id} type=permission "
                f"payload_hash={payload_hash} record_ids={sorted(ids)}"
            )
        lines.extend(
            [
                "处理建议：",
                "  1) 人工确认每组中应保留的权限申请；",
                "  2) 删除或归档其余记录（不自动删除/合并/修改业务数据）；",
                "  3) 重新执行 alembic upgrade head。",
            ]
        )
        raise RuntimeError("\n".join(lines))

    for request_id, _, payload, new_hash in prepared:
        bind.execute(
            sa.text(
                "UPDATE op_requests "
                "SET payload = CAST(:payload AS jsonb), payload_hash = :payload_hash "
                "WHERE id = :request_id"
            ),
            {
                "payload": json.dumps(payload, ensure_ascii=False),
                "payload_hash": new_hash,
                "request_id": request_id,
            },
        )


def downgrade() -> None:
    """数据规范化不可逆，降级不做处理。"""
