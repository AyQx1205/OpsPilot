"""申请记录接口：只暴露调用人是成员的项目下的申请单。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session, pagination, require_user
from app.core.errors import ForbiddenError, NotFoundError
from app.db.models.enums import RequestStatus
from app.db.models.users import User
from app.db.repositories.workflow import OpRequestRepository
from app.mcp.server.guard import member_project_ids
from app.schemas.common import Page, PageParams
from app.schemas.workflow import OpRequestRead

router = APIRouter(tags=["request"], dependencies=[Depends(require_user)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
PageDep = Annotated[PageParams, Depends(pagination)]
UserDep = Annotated[User, Depends(require_user)]


@router.get("/requests", response_model=Page[OpRequestRead], summary="申请记录")
async def list_requests(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    request_status: Annotated[RequestStatus | None, Query(alias="status")] = None,
    project_id: Annotated[int | None, Query(ge=1)] = None,
    mine: Annotated[bool, Query(description="只看自己提交的申请")] = False,
) -> Page[OpRequestRead]:
    project_ids = await member_project_ids(session, user.id)
    if not project_ids:
        return Page(items=[], total=0, limit=page.limit, offset=page.offset)
    if project_id is not None and project_id not in project_ids:
        raise ForbiddenError("只能查询自己参与的项目", code="PROJECT_FORBIDDEN")

    rows, total = await OpRequestRepository(session).list(
        status=request_status,
        project_id=project_id,
        project_ids=None if project_id is not None else project_ids,
        applicant_id=user.id if mine else None,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[OpRequestRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/requests/{request_id}", response_model=OpRequestRead, summary="申请详情")
async def get_request(request_id: int, session: SessionDep, user: UserDep) -> OpRequestRead:
    request = await OpRequestRepository(session).get(request_id)
    if request is None:
        raise NotFoundError(f"申请单 {request_id} 不存在")
    project_ids = await member_project_ids(session, user.id)
    if request.project_id not in project_ids:
        raise NotFoundError(f"申请单 {request_id} 不存在")
    return OpRequestRead.model_validate(request)
