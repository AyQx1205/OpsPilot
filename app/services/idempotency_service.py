"""提交幂等：`client_request_id` → task_id 的 Redis 映射（阶段七）。

Redis 只做**快路径**：命中就直接返回已有任务；未命中回落到数据库唯一约束，
因此即使 Redis 丢数据或不可用，也不会重复建单。
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.redis import RedisClient

logger = logging.getLogger(__name__)


def _key(client_request_id: str) -> str:
    return f"idem:client_request:{client_request_id}"


async def lookup_task_id(redis: RedisClient, client_request_id: str) -> str | None:
    try:
        cached: Any = await redis.get_json(redis.key(_key(client_request_id)))
    except Exception as exc:
        logger.warning(
            "idempotency.unavailable", extra={"event": "idempotency", "error_code": type(exc).__name__}
        )
        return None
    if isinstance(cached, dict):
        task_id = cached.get("task_id")
        return str(task_id) if task_id else None
    return None


async def remember(
    redis: RedisClient, client_request_id: str, task_id: str, *, ttl_seconds: int
) -> None:
    try:
        await redis.set_json(
            redis.key(_key(client_request_id)), {"task_id": task_id}, ttl_seconds=ttl_seconds
        )
    except Exception as exc:
        logger.warning(
            "idempotency.write_failed",
            extra={"event": "idempotency", "error_code": type(exc).__name__},
        )
