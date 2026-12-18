"""Redis 分布式锁：任务级互斥（阶段七）。

语义：
1. `set_nx` + 唯一 token 抢锁，TTL 到期自动释放，避免死锁；
2. 释放时用 Lua 比较 token，只删除自己持有的锁；
3. Redis 不可用时 `optional_task_lock` 降级为"无锁放行"并告警。

注意：OPS-004 起任务执行互斥改由 PostgreSQL advisory lock + 租约保证，
本模块的 Redis 锁不再参与任务正确性判定（仅保留通用能力与回归用例）。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.core.redis import RedisClient

logger = logging.getLogger(__name__)


def task_lock_key(task_id: str) -> str:
    return f"lock:task:{task_id}"


@asynccontextmanager
async def redis_lock(
    redis: RedisClient, key: str, *, ttl_seconds: int, token: str | None = None
) -> AsyncIterator[bool]:
    """标准 Redis 锁；yield False 表示已被别人持有。"""
    owner = token or uuid.uuid4().hex
    acquired = await redis.set_nx(key, owner, ttl_seconds=ttl_seconds)
    try:
        yield acquired
    finally:
        if acquired:
            try:
                await redis.release_lock(key, owner)
            except Exception:  # 释放失败交给 TTL 兜底
                logger.warning(
                    "redis.release_lock_failed", extra={"event": "lock", "key": key}
                )


@asynccontextmanager
async def optional_task_lock(
    redis: RedisClient, task_id: str, *, ttl_seconds: int
) -> AsyncIterator[bool]:
    """任务锁：Redis 连接异常时降级放行，其余情况严格互斥。"""
    key = redis.key(task_lock_key(task_id))
    owner = uuid.uuid4().hex
    try:
        acquired = await redis.set_nx(key, owner, ttl_seconds=ttl_seconds)
    except Exception as exc:
        logger.warning(
            "redis.task_lock_unavailable",
            extra={"event": "lock", "error_code": type(exc).__name__, "task_id": task_id},
        )
        yield True
        return

    try:
        yield acquired
    finally:
        if acquired:
            try:
                await redis.release_lock(key, owner)
            except Exception:
                logger.warning(
                    "redis.release_lock_failed",
                    extra={"event": "lock", "key": key, "task_id": task_id},
                )
