"""ID 与幂等键生成。

- 任务 ID 直接作为 LangGraph 的 thread_id。
- 申请单号形如 REQ-20261212-0007，便于人工沟通与审计检索。
- 幂等键用于 executions 台账，保证恢复工作流时不重复产生副作用。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any


def new_task_id() -> str:
    return str(uuid.uuid4())


def new_request_no(when: datetime, seq: int, *, prefix: str = "REQ") -> str:
    """生成人类可读的申请单号。seq 由仓储层按天分配。"""
    if seq < 1:
        raise ValueError("seq 必须为正整数")
    return f"{prefix}-{when:%Y%m%d}-{seq:04d}"


def canonical_json(data: Any) -> str:
    """稳定序列化：字典键排序、无多余空白，保证同一入参得到同一字符串。"""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def payload_hash(payload: dict[str, Any]) -> str:
    """申请单内容指纹，用于重复申请检查。"""
    return sha256_hex(canonical_json(payload))


def idempotency_key(task_id: str, step_no: int, tool: str, args: dict[str, Any]) -> str:
    """一次工具调用的幂等键：任务 + 步骤 + 工具 + 入参指纹。"""
    return f"{task_id}:{step_no}:{tool}:{sha256_hex(canonical_json(args))[:12]}"
