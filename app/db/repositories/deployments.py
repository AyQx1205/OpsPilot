"""部署记录仓储。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select

from app.db.models.access import Deployment
from app.db.models.enums import ProjectEnv
from app.db.repositories.base import BaseRepository, fetch_page


class DeploymentRepository(BaseRepository):
    async def get(
        self, project_id: int, service_name: str, env: ProjectEnv
    ) -> Deployment | None:
        return await self.session.scalar(
            select(Deployment).where(
                Deployment.project_id == project_id,
                Deployment.service_name == service_name,
                Deployment.env == env,
            )
        )

    async def list(
        self,
        *,
        project_id: int | None = None,
        project_ids: Sequence[int] | None = None,
        service_name: str | None = None,
        env: ProjectEnv | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Deployment], int]:
        stmt = select(Deployment).order_by(Deployment.id)
        if project_id is not None:
            stmt = stmt.where(Deployment.project_id == project_id)
        if project_ids is not None:
            stmt = stmt.where(Deployment.project_id.in_(list(project_ids)))
        if service_name is not None:
            stmt = stmt.where(Deployment.service_name == service_name)
        if env is not None:
            stmt = stmt.where(Deployment.env == env)
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)
