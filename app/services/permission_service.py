"""权限判定服务。

刻意保持"判定"与"查询"分离：`is_grant_active` 不依赖数据库，规则可单测；
过期判定统一使用可注入时钟，避免测试依赖系统时间。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.db.models.access import Permission
from app.db.models.enums import PermissionStatus
from app.db.repositories.permissions import PermissionRepository


def is_grant_active(
    *, status: PermissionStatus | str, expires_at: datetime | None, now: datetime
) -> bool:
    """授权是否在给定时刻有效：状态为 active 且未过期（无过期时间表示永久）。"""
    if status != PermissionStatus.ACTIVE:
        return False
    return expires_at is None or expires_at > now


async def has_permission(
    session: AsyncSession,
    *,
    project_id: int,
    user_id: int,
    permission_code: str,
    now: datetime | None = None,
) -> bool:
    moment = now or clock.now()
    grant = await PermissionRepository(session).get_active(
        project_id, user_id, permission_code, now=moment
    )
    if grant is None:
        return False
    return is_grant_active(status=grant.status, expires_at=grant.expires_at, now=moment)


async def list_effective_permissions(
    session: AsyncSession,
    *,
    project_id: int,
    user_id: int,
    now: datetime | None = None,
) -> Sequence[Permission]:
    moment = now or clock.now()
    rows, _ = await PermissionRepository(session).list(
        project_id=project_id, user_id=user_id, active_only=True, now=moment, limit=100, offset=0
    )
    return rows
