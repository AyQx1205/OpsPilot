"""统一的项目级授权服务。

所有 REST 接口的“谁能看什么 / 谁能做什么”判定都集中在这里，避免各路由各自
拼接成员关系。约定：

- 列表查询：先用 SQL 取“可见项目集合”，再交给仓储做 `IN` / `JOIN` 过滤，
  不把全局数据读进内存再过滤；
- 对象详情：不存在与无权访问返回**相同**的 404，避免通过状态码枚举对象；
- 任务及其子资源仅申请人本人可见；申请/审批按项目成员可见；
- 写审批继续走 `workflow_service.record_approval_decision()`，本服务不复制状态机。
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError
from app.db.models.enums import UserRole
from app.db.models.projects import ProjectMember
from app.db.models.users import User
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.repositories.projects import MemberRepository
from app.db.repositories.workflow import (
    ApprovalRepository,
    OpRequestRepository,
    TaskRepository,
)
from app.mcp.server.guard import ROLE_RANK


class AuthorizationService:
    """按请求会话构造，集中成员关系、角色、对象归属与可见集合。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------ 项目可见性 ------------------------------

    async def visible_project_ids(self, user_id: int) -> list[int]:
        """SQL 侧直接取成员项目 id（不加载项目对象）。"""
        rows = await self._session.scalars(
            select(ProjectMember.project_id)
            .where(ProjectMember.user_id == user_id)
            .order_by(ProjectMember.project_id)
        )
        return [int(item) for item in rows.all()]

    async def role_of(self, user_id: int, project_id: int) -> UserRole | None:
        return await MemberRepository(self._session).role_of(project_id, user_id)

    async def require_member(self, user_id: int, project_id: int) -> UserRole:
        """要求成员关系；非成员与项目不存在都返回 404。"""
        role = await self.role_of(user_id, project_id)
        if role is None:
            raise NotFoundError(f"项目 {project_id} 不存在")
        return role

    async def require_role(
        self, user_id: int, project_id: int, minimum: UserRole, *, code: str = "FORBIDDEN"
    ) -> UserRole:
        """要求项目角色不低于 minimum；非成员 404，角色不足 403。"""
        role = await self.require_member(user_id, project_id)
        if ROLE_RANK[role] < ROLE_RANK[minimum]:
            raise ForbiddenError(
                f"需要 {minimum.value} 及以上项目角色",
                code=code,
                details={"required_role": minimum.value, "role": role.value},
            )
        return role

    async def require_visible_project(self, user_id: int, project_id: int) -> UserRole:
        """显式按项目过滤时使用：不可见项目直接 403（与既有 /requests 行为一致）。"""
        role = await self.role_of(user_id, project_id)
        if role is None:
            raise ForbiddenError(
                f"用户 {user_id} 不是项目 {project_id} 的成员",
                code="PROJECT_FORBIDDEN",
            )
        return role

    async def visible_user_ids(self, user_id: int) -> list[int]:
        """本人 + 与自己共享任一项目成员的用户（用于 /users 列表）。"""
        project_ids = await self.visible_project_ids(user_id)
        if not project_ids:
            return [user_id]
        rows = await self._session.scalars(
            select(ProjectMember.user_id)
            .where(ProjectMember.project_id.in_(project_ids))
            .distinct()
            .order_by(ProjectMember.user_id)
        )
        visible = {int(item) for item in rows.all()}
        visible.add(user_id)
        return sorted(visible)

    # ------------------------------ 对象归属 ------------------------------

    async def require_task_owner(self, user_id: int, task_id: uuid.UUID) -> Task:
        """任务及其子资源仅 owner 可见；不存在与无权访问同为 404。"""
        task = await TaskRepository(self._session).get(task_id)
        if task is None or task.user_id != user_id:
            raise NotFoundError(f"任务 {task_id} 不存在")
        return task

    async def require_request_member(self, user_id: int, request_id: int) -> OpRequest:
        """申请单按项目成员可见；非成员与不存在同为 404。"""
        request = await OpRequestRepository(self._session).get(request_id)
        if request is None or await self.role_of(user_id, request.project_id) is None:
            raise NotFoundError(f"申请单 {request_id} 不存在")
        return request

    async def require_approval_member(self, user_id: int, approval_id: int) -> Approval:
        """审批单按所属申请的项目成员可见；非成员与不存在同为 404。"""
        approval = await ApprovalRepository(self._session).get(approval_id)
        if approval is None:
            raise NotFoundError(f"审批单 {approval_id} 不存在")
        request = await OpRequestRepository(self._session).get(approval.request_id)
        if request is None or await self.role_of(user_id, request.project_id) is None:
            raise NotFoundError(f"审批单 {approval_id} 不存在")
        return approval

    # ------------------------------ 用户可见性 ------------------------------

    async def can_see_email(self, viewer_id: int, target: User) -> bool:
        """邮箱只对本人可见。"""
        return viewer_id == target.id
