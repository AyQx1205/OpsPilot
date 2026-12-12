"""仓储层公共能力：分页查询与计数。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession


class BaseRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session


async def fetch_page[T](
    session: AsyncSession, stmt: Select[tuple[T]], *, limit: int, offset: int
) -> tuple[Sequence[T], int]:
    """执行一次 count 与一次分页查询，返回 (rows, total)。"""
    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = await session.scalar(count_stmt)
    rows = await session.scalars(stmt.limit(limit).offset(offset))
    return rows.all(), int(total or 0)
