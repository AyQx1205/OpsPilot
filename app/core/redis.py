"""Redis 客户端封装。

阶段一提供连接管理与通用能力（幂等键、分布式锁、只读缓存）；
阶段七会在 Celery 与查询缓存中真正使用。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar, cast

from redis.asyncio import Redis

from app.core.config import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Redis 连接/读写超时：避免网络异常时请求无限挂起（秒）
SOCKET_CONNECT_TIMEOUT = 2.0
SOCKET_TIMEOUT = 5.0

# 只有持有者才能释放锁，避免误删其他进程重新抢到的同名锁
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class RedisClient:
    def __init__(self, settings: Settings) -> None:
        self._client: Redis = Redis.from_url(
            settings.redis_connection_url,
            decode_responses=True,
            socket_connect_timeout=SOCKET_CONNECT_TIMEOUT,
            socket_timeout=SOCKET_TIMEOUT,
        )
        self._prefix = settings.redis_key_prefix
        self._default_ttl = settings.cache_ttl_seconds

    @property
    def raw(self) -> Redis:
        return self._client

    def key(self, *parts: str) -> str:
        """统一加前缀，避免与其他项目共用实例时冲突。"""
        return ":".join((self._prefix, *parts))

    async def ping(self) -> bool:
        return bool(await self._client.ping())

    async def close(self) -> None:
        await self._client.aclose()

    async def set_nx(self, key: str, value: str = "1", ttl_seconds: int | None = None) -> bool:
        """SET NX：返回 True 表示抢到了锁/幂等占位。"""
        result = await self._client.set(key, value, nx=True, ex=ttl_seconds)
        return bool(result)

    async def get_str(self, key: str) -> str | None:
        return await self._client.get(key)

    async def release_lock(self, key: str, token: str) -> bool:
        """Lua 比较持有者后删除，保证只释放自己持有的锁。"""
        # redis-py 的 eval 类型标注为 str | Awaitable[str]，异步连接下实际是协程
        released = await self._client.eval(_RELEASE_LOCK_SCRIPT, 1, key, token)  # type: ignore[misc]
        return bool(released)

    async def delete_prefix(self, prefix: str) -> int:
        """按前缀清理缓存（scan 而非 keys，避免阻塞 Redis）。"""
        deleted = 0
        batch: list[str] = []
        async for key in self._client.scan_iter(match=f"{prefix}*", count=200):
            batch.append(str(key))
            if len(batch) >= 200:
                deleted += int(await self._client.delete(*batch))
                batch.clear()
        if batch:
            deleted += int(await self._client.delete(*batch))
        return deleted

    async def get_json(self, key: str) -> Any | None:
        raw = await self._client.get(key)
        if raw is None:
            return None
        return json.loads(raw)

    async def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            # TTL=0 表示停用缓存：宁可少缓存，也不写永久键
            logger.warning("redis.cache_disabled", extra={"event": "cache", "key": key})
            return
        payload = json.dumps(value, ensure_ascii=False, default=str)
        await self._client.set(key, payload, ex=ttl)

    async def get_or_set(
        self, key: str, factory: Callable[[], Awaitable[T]], ttl_seconds: int | None = None
    ) -> T:
        """缓存穿透后的读扩散保护：命中直接返回，未命中调用 factory 并回填。"""
        cached = await self.get_json(key)
        if cached is not None:
            return cast("T", cached)
        value = await factory()
        await self.set_json(key, value, ttl_seconds)
        return value

    async def delete(self, *keys: str) -> int:
        if not keys:
            return 0
        return int(await self._client.delete(*keys))
