"""申请记录接口：只暴露调用人是成员的项目下的申请单。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session, pagination, require_user
from app.db.models.enums import RequestStatus
from app.db.models.users import User
from app.db.repositories.workflow import OpRequestRepository
from app.schemas.common import Page, PageParams
from app.schemas.workflow import OpRequestRead
from app.services.authorization_service import AuthorizationService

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
    authorization = AuthorizationService(session)
    project_ids = await authorization.visible_project_ids(user.id)
    if not project_ids:
        return Page(items=[], total=0, limit=page.limit, offset=page.offset)
    if project_id is not None:
        # 显式 project_id 不得扩大可见范围
        await authorization.require_visible_project(user.id, project_id)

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
    request = await AuthorizationService(session).require_request_member(user.id, request_id)
    return OpRequestRead.model_validate(request)
