"""只读缓存：项目详情与项目成员（阶段七）。

选择这两类数据的理由：
1. 读多写少，且只由种子/重置流程变更，缓存不会影响审批判定；
2. 配额与资源是高频变化数据，**不缓存**，避免策略引擎拿到过期余量。

Redis 不可用时全部降级为直查数据库（`cache` 返回 False），只影响性能不影响正确性。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import RedisClient
from app.db.repositories.projects import MemberRepository, ProjectRepository
from app.db.repositories.users import UserRepository

logger = logging.getLogger(__name__)

CACHE_ROOT = "cache"


def project_key(project_id: int) -> str:
    return f"cache:project:{project_id}"


def members_key(project_id: int) -> str:
    return f"cache:members:{project_id}"


async def _safe_get(redis: RedisClient, key: str) -> Any | None:
    try:
        return await redis.get_json(redis.key(key))
    except Exception as exc:
        logger.warning(
            "cache.unavailable", extra={"event": "cache", "error_code": type(exc).__name__}
        )
        return None


async def _safe_set(redis: RedisClient, key: str, value: Any, ttl: int) -> None:
    try:
        await redis.set_json(redis.key(key), value, ttl_seconds=ttl)
    except Exception as exc:
        logger.warning(
            "cache.write_failed", extra={"event": "cache", "error_code": type(exc).__name__}
        )


async def get_project(
    redis: RedisClient,
    session: AsyncSession,
    project_id: int,
    *,
    ttl_seconds: int,
) -> tuple[dict[str, Any] | None, bool]:
    """返回 (项目字典, 是否命中缓存)。None 表示项目不存在（不缓存空值）。"""
    cached = await _safe_get(redis, project_key(project_id))
    if isinstance(cached, dict):
        return cached, True

    project = await ProjectRepository(session).get(project_id)
    if project is None:
        return None, False
    payload = {
        "id": project.id,
        "code": project.code,
        "name": project.name,
        "env": project.env.value,
        "owner_id": project.owner_id,
    }
    await _safe_set(redis, project_key(project_id), payload, ttl_seconds)
    return payload, False


async def get_members(
    redis: RedisClient,
    session: AsyncSession,
    project_id: int,
    *,
    ttl_seconds: int,
) -> tuple[list[dict[str, Any]], bool]:
    """整表缓存项目成员（单项目成员量很小），分页在内存里做。"""
    cached = await _safe_get(redis, members_key(project_id))
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)], True

    rows, _ = await MemberRepository(session).list_by_project(
        project_id, limit=200, offset=0
    )
    users = await UserRepository(session).get_many([row.user_id for row in rows])
    items = [
        {
            "user_id": row.user_id,
            "username": users[row.user_id].username if row.user_id in users else str(row.user_id),
            "display_name": users[row.user_id].display_name if row.user_id in users else "",
            "role": row.role.value,
            "joined_at": row.joined_at.isoformat(),
        }
        for row in rows
    ]
    await _safe_set(redis, members_key(project_id), items, ttl_seconds)
    return items, False


async def invalidate_project(redis: RedisClient, project_id: int) -> int:
    try:
        return await redis.delete(redis.key(project_key(project_id)), redis.key(members_key(project_id)))
    except Exception:
        logger.warning("cache.invalidate_failed", extra={"event": "cache"})
        return 0


async def invalidate_all(redis: RedisClient) -> int:
    try:
        return await redis.delete_prefix(redis.key(CACHE_ROOT))
    except Exception:
        logger.warning("cache.invalidate_failed", extra={"event": "cache"})
        return 0
