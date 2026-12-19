"""项目与项目成员仓储。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select

from app.db.models.enums import ProjectEnv, UserRole
from app.db.models.projects import Project, ProjectMember
from app.db.repositories.base import BaseRepository, fetch_page


class ProjectRepository(BaseRepository):
    async def get(self, project_id: int) -> Project | None:
        return await self.session.get(Project, project_id)

    async def get_by_code(self, code: str) -> Project | None:
        return await self.session.scalar(select(Project).where(Project.code == code))

    async def list(
        self,
        *,
        env: ProjectEnv | None = None,
        owner_id: int | None = None,
        project_ids: Sequence[int] | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Project], int]:
        stmt = select(Project).order_by(Project.id)
        if env is not None:
            stmt = stmt.where(Project.env == env)
        if owner_id is not None:
            stmt = stmt.where(Project.owner_id == owner_id)
        if project_ids is not None:
            stmt = stmt.where(Project.id.in_(list(project_ids)))
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)


class MemberRepository(BaseRepository):
    async def get(self, project_id: int, user_id: int) -> ProjectMember | None:
        return await self.session.scalar(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
            )
        )

    async def role_of(self, project_id: int, user_id: int) -> UserRole | None:
        member = await self.get(project_id, user_id)
        return member.role if member else None

    async def list_by_project(
        self, project_id: int, *, limit: int = 50, offset: int = 0
    ) -> tuple[Sequence[ProjectMember], int]:
        stmt = (
            select(ProjectMember)
            .where(ProjectMember.project_id == project_id)
            .order_by(ProjectMember.id)
        )
        return await fetch_page(self.session, stmt, limit=limit, offset=offset)
