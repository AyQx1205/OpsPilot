"""用户仓储。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select

from app.db.models.users import User
from app.db.repositories.base import BaseRepository, fetch_page


class UserRepository(BaseRepository):
    async def get(self, user_id: int) -> User | None:
        return await self.session.get(User, user_id)

    async def get_by_username(self, username: str) -> User | None:
        return await self.session.scalar(select(User).where(User.username == username))

    async def get_by_external_subject(self, external_subject: str) -> User | None:
        """OIDC 主体映射：只按 external_subject 精确匹配，不回退 username/email。"""
        return await self.session.scalar(
            select(User).where(User.external_subject == external_subject)
        )

    async def list(
        self,
        *,
        is_active: bool | None = None,
        user_ids: Sequence[int] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[User], int]:
        stmt = select(User).order_by(User.id)
        if is_active is not None:
            stmt = stmt.where(User.is_active.is_(is_active))
        if user_ids is not None:
            stmt = stmt.where(User.id.in_(list(user_ids)))
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)

    async def get_many(self, user_ids: Sequence[int]) -> dict[int, User]:
        if not user_ids:
            return {}
        rows = await self.session.scalars(select(User).where(User.id.in_(user_ids)))
        return {user.id: user for user in rows}
