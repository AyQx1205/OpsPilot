"""资源与配额仓储。"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import Numeric, func, or_, select
from sqlalchemy import cast as sa_cast

from app.db.models.enums import ResourceStatus, ResourceType
from app.db.models.resources import Resource, ResourceQuota
from app.db.repositories.base import BaseRepository, fetch_page


class ResourceRepository(BaseRepository):
    async def get(self, resource_id: int) -> Resource | None:
        return await self.session.get(Resource, resource_id)

    async def get_by_code(self, code: str) -> Resource | None:
        return await self.session.scalar(select(Resource).where(Resource.code == code))

    async def list(
        self,
        *,
        project_id: int | None = None,
        project_ids: Sequence[int] | None = None,
        include_unassigned: bool = False,
        resource_type: ResourceType | None = None,
        status: ResourceStatus | None = None,
        min_cpu: float | None = None,
        min_memory_gb: float | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Resource], int]:
        stmt = select(Resource).order_by(Resource.id)
        if project_id is not None:
            stmt = stmt.where(Resource.project_id == project_id)
        elif project_ids is not None:
            # 限定在调用人参与的项目内，可选包含未分配的公共资源池
            if include_unassigned:
                stmt = stmt.where(
                    or_(
                        Resource.project_id.in_(project_ids),
                        Resource.project_id.is_(None),
                    )
                )
            else:
                stmt = stmt.where(Resource.project_id.in_(project_ids))
        if resource_type is not None:
            stmt = stmt.where(Resource.type == resource_type)
        if status is not None:
            stmt = stmt.where(Resource.status == status)
        spec = cast(Any, Resource.spec)
        if min_cpu is not None:
            stmt = stmt.where(sa_cast(spec["cpu"].astext, Numeric(10, 2)) >= Decimal(str(min_cpu)))
        if min_memory_gb is not None:
            stmt = stmt.where(
                sa_cast(spec["memory_gb"].astext, Numeric(10, 2)) >= Decimal(str(min_memory_gb))
            )
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)

    async def aggregate_allocated(
        self, project_id: int, resource_type: ResourceType
    ) -> tuple[Decimal, Decimal, int]:
        """实时聚合已分配用量，避免冗余计数器与实际状态不一致。"""
        spec = cast(Any, Resource.spec)
        cpu = sa_cast(spec["cpu"].astext, Numeric(10, 2))
        memory = sa_cast(spec["memory_gb"].astext, Numeric(10, 2))
        stmt = (
            select(
                func.coalesce(func.sum(cpu), 0),
                func.coalesce(func.sum(memory), 0),
                func.count(Resource.id),
            )
            .where(
                Resource.project_id == project_id,
                Resource.type == resource_type,
                Resource.status == ResourceStatus.ALLOCATED,
            )
            .select_from(Resource)
        )
        row = (await self.session.execute(stmt)).one()
        return Decimal(str(row[0])), Decimal(str(row[1])), int(row[2])


class QuotaRepository(BaseRepository):
    async def get(self, project_id: int, resource_type: ResourceType) -> ResourceQuota | None:
        return await self.session.scalar(
            select(ResourceQuota).where(
                ResourceQuota.project_id == project_id,
                ResourceQuota.resource_type == resource_type,
            )
        )

    async def get_for_update(
        self, project_id: int, resource_type: ResourceType
    ) -> ResourceQuota | None:
        """锁住配额行：同一项目的配额判定串行化，避免并发超卖。"""
        return await self.session.scalar(
            select(ResourceQuota)
            .where(
                ResourceQuota.project_id == project_id,
                ResourceQuota.resource_type == resource_type,
            )
            .with_for_update()
        )

    async def list_by_project(self, project_id: int) -> Sequence[ResourceQuota]:
        rows = await self.session.scalars(
            select(ResourceQuota)
            .where(ResourceQuota.project_id == project_id)
            .order_by(ResourceQuota.id)
        )
        return rows.all()
