"""权限授予仓储。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import or_, select

from app.db.models.access import Permission
from app.db.models.enums import PermissionStatus
from app.db.repositories.base import BaseRepository, fetch_page


class PermissionRepository(BaseRepository):
    async def list(
        self,
        *,
        project_id: int | None = None,
        project_ids: Sequence[int] | None = None,
        user_id: int | None = None,
        active_only: bool = False,
        now: datetime | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Permission], int]:
        stmt = select(Permission).order_by(Permission.id)
        if project_id is not None:
            stmt = stmt.where(Permission.project_id == project_id)
        if project_ids is not None:
            stmt = stmt.where(Permission.project_id.in_(list(project_ids)))
        if user_id is not None:
            stmt = stmt.where(Permission.user_id == user_id)
        if active_only:
            stmt = stmt.where(Permission.status == PermissionStatus.ACTIVE)
            if now is not None:
                stmt = stmt.where(
                    or_(Permission.expires_at.is_(None), Permission.expires_at > now)
                )
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)

    async def get_active(
        self, project_id: int, user_id: int, permission_code: str, *, now: datetime
    ) -> Permission | None:
        return await self.session.scalar(
            select(Permission).where(
                Permission.project_id == project_id,
                Permission.user_id == user_id,
                Permission.permission_code == permission_code,
                Permission.status == PermissionStatus.ACTIVE,
                or_(Permission.expires_at.is_(None), Permission.expires_at > now),
            )
        )
