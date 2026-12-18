"""审批接口：查询审批记录、审批通过/拒绝。

并发与幂等：
1. 授权与状态迁移全部在领域命令 `workflow_service.record_approval_decision` 中完成
   （按任务整单 `FOR UPDATE`，避免并发决策死锁或互相覆盖）；接口只负责身份解析，
   不再单独持有审批授权规则；
2. 只有 `pending` 才能被决策，重复处理返回 **409**；
3. 决策落库后只投递"请恢复"的固定信号，审批内容不经过队列。
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings, get_session, pagination, require_user
from app.core.config import Settings
from app.core.errors import NotFoundError, ServiceUnavailableError
from app.db.models.enums import ApprovalStatus
from app.db.models.users import User
from app.db.repositories.projects import MemberRepository
from app.db.repositories.workflow import ApprovalRepository, OpRequestRepository
from app.mcp.server.guard import member_project_ids
from app.schemas.common import Page, PageParams
from app.schemas.workflow import (
    ApprovalDecisionRequest,
    ApprovalDecisionResult,
    ApprovalRead,
)
from app.services import workflow_service as wf
from app.services.task_dispatch import enqueue_resume, mark_task_failed

router = APIRouter(tags=["approval"], dependencies=[Depends(require_user)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
PageDep = Annotated[PageParams, Depends(pagination)]
UserDep = Annotated[User, Depends(require_user)]
StatusQuery = Annotated[ApprovalStatus | None, Query(alias="status")]


@router.get("/approvals", response_model=Page[ApprovalRead], summary="审批记录")
async def list_approvals(
    session: SessionDep,
    page: PageDep,
    user: UserDep,
    approval_status: StatusQuery = None,
    task_id: Annotated[uuid.UUID | None, Query()] = None,
) -> Page[ApprovalRead]:
    project_ids = await member_project_ids(session, user.id)
    if not project_ids:
        return Page(items=[], total=0, limit=page.limit, offset=page.offset)
    rows, total = await ApprovalRepository(session).list(
        status=approval_status,
        task_id=task_id,
        project_ids=project_ids,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[ApprovalRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/approvals/{approval_id}", response_model=ApprovalRead, summary="审批详情")
async def get_approval(
    approval_id: int, session: SessionDep, user: UserDep
) -> ApprovalRead:
    approval = await ApprovalRepository(session).get(approval_id)
    if approval is None:
        raise NotFoundError(f"审批单 {approval_id} 不存在")
    request = await OpRequestRepository(session).get(approval.request_id)
    if request is None or await MemberRepository(session).role_of(request.project_id, user.id) is None:
        raise NotFoundError(f"审批单 {approval_id} 不存在")
    return ApprovalRead.model_validate(approval)


async def _decide(
    *,
    approval_id: int,
    decision: str,
    payload: ApprovalDecisionRequest,
    background: BackgroundTasks,
    session: AsyncSession,
    settings: Settings,
    user: User,
) -> ApprovalDecisionResult:
    now = wf.business_now(settings)
    # 唯一的人类审批写入口：授权、自审批限制、pending/过期校验都在命令内部完成
    result = await wf.record_approval_decision(
        session,
        approval_id=approval_id,
        approver_id=user.id,
        decision=decision,
        comment=payload.comment,
        now=now,
    )
    await session.commit()
    task_id = result["task_id"]
    try:
        # 只发唤醒信号：worker 从数据库读取已经落库的审批决定
        enqueue_resume(str(task_id), settings, background)
    except ServiceUnavailableError:
        # 审批已落库但恢复未投递：任务落为 failed，避免停在 waiting_approval 且无法重试
        await mark_task_failed(
            settings, str(task_id), "RESUME_ERROR", "审批后恢复未投递到 worker"
        )
        raise
    return ApprovalDecisionResult(
        approval_id=approval_id,
        task_id=task_id,
        decision=decision,
        status=wf.DECISION_TO_APPROVAL[decision],
        request_ids=result["request_ids"],
        resumed=True,
    )


@router.post(
    "/approvals/{approval_id}/approve",
    response_model=ApprovalDecisionResult,
    summary="审批通过",
)
async def approve(
    approval_id: int,
    payload: ApprovalDecisionRequest,
    background: BackgroundTasks,
    session: SessionDep,
    settings: SettingsDep,
    user: UserDep,
) -> ApprovalDecisionResult:
    return await _decide(
        approval_id=approval_id,
        decision="approved",
        payload=payload,
        background=background,
        session=session,
        settings=settings,
        user=user,
    )


@router.post(
    "/approvals/{approval_id}/reject",
    response_model=ApprovalDecisionResult,
    summary="审批拒绝",
)
async def reject(
    approval_id: int,
    payload: ApprovalDecisionRequest,
    background: BackgroundTasks,
    session: SessionDep,
    settings: SettingsDep,
    user: UserDep,
) -> ApprovalDecisionResult:
    return await _decide(
        approval_id=approval_id,
        decision="rejected",
        payload=payload,
        background=background,
        session=session,
        settings=settings,
        user=user,
    )
