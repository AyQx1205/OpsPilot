"""判定与审批阶段：decide / request / approve。

阶段六起这三个节点都依赖数据库，因此改为工厂函数注入会话与配置：

- `decide`：调用确定性策略引擎（唯一裁决点），任何异常都按 fail-closed 拒绝；
- `request`：幂等创建 `op_requests` + `approvals`，恢复工作流不会重复建单；
- `approve`：`interrupt` 之前只读，恢复后把决策以 CAS 方式落到审批单。

`interrupt()` 之前的代码在恢复时会重跑，因此 `approve` 的前半段必须无副作用。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.state import OpsState
from app.db.repositories.workflow import ApprovalRepository
from app.services import workflow_service as wf

logger = logging.getLogger(__name__)

NodeFn = Callable[[OpsState], Coroutine[Any, Any, dict[str, Any]]]
SessionFactory = async_sessionmaker[AsyncSession]


def unavailable_policy(code: str, message: str) -> dict[str, Any]:
    """策略无法执行时的 fail-closed 报告。"""
    return {
        "decision": "deny",
        "risk_level": 0,
        "approval_required": False,
        "violations": [
            {"rule": "project_scope", "code": code, "message": message, "fatal": True}
        ],
        "cited_chunks": [],
        "rules": [],
        "evaluated_at": "",
    }


def _task_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value:
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


def make_decide(factory: SessionFactory | None, settings: Any) -> NodeFn:
    async def decide(state: OpsState) -> dict[str, Any]:
        if factory is None or settings is None:
            report = unavailable_policy(
                "POLICY_CONTEXT_UNAVAILABLE", "缺少数据库会话，无法执行策略判定"
            )
        else:
            try:
                async with wf.transaction(factory) as session:
                    report = await wf.evaluate_task(session, state=dict(state), settings=settings)
            except Exception:
                logger.exception(
                    "agent.decide_failed",
                    extra={"event": "decide", "task_id": state.get("task_id")},
                )
                report = unavailable_policy(
                    "POLICY_ENGINE_ERROR", "策略引擎异常，按 fail-closed 拒绝执行"
                )
        logger.info(
            "agent.decide",
            extra={
                "event": "decide",
                "task_id": state.get("task_id"),
                "status": report.get("decision"),
            },
        )
        return {"policy": report}

    return decide


def make_request(factory: SessionFactory | None, settings: Any) -> NodeFn:
    async def request(state: OpsState) -> dict[str, Any]:
        empty: dict[str, Any] = {
            "request_ids": [],
            "request_nos": [],
            "approval_ids": [],
        }
        policy: dict[str, Any] = dict(state.get("policy") or {})
        drafts = state.get("drafts") or []
        task_id = _task_uuid(state.get("task_id"))
        user_id = state.get("user_id")
        if (
            factory is None
            or settings is None
            or task_id is None
            or not isinstance(user_id, int)
            or not drafts
            or policy.get("decision") == "deny"
        ):
            return empty

        async with wf.transaction(factory) as session:
            project = await wf.resolve_project(
                session, project_id=state.get("project_id"), slots=state.get("slots") or {}
            )
            if project is None:
                logger.warning(
                    "agent.request_without_project",
                    extra={"event": "request", "task_id": str(task_id)},
                )
                return empty
            created = await wf.create_requests(
                session,
                task_id=task_id,
                user_id=user_id,
                project_id=project.id,
                drafts=drafts,
                policy=policy,
                settings=settings,
            )
        logger.info(
            "agent.request_created",
            extra={
                "event": "request",
                "task_id": str(task_id),
                "status": len(created.request_nos),
            },
        )
        return created.as_state()

    return request


def make_approve(factory: SessionFactory | None, settings: Any) -> NodeFn:
    async def approve(state: OpsState) -> dict[str, Any]:
        policy: dict[str, Any] = dict(state.get("policy") or {})
        task_id = _task_uuid(state.get("task_id"))
        expires_at: str | None = None

        # 1) 中断前只读（恢复时会被重跑）
        if factory is not None and task_id is not None:
            async with wf.transaction(factory) as session:
                approvals = list(await ApprovalRepository(session).list_by_task(task_id))
            if approvals:
                expires_at = min(item.expires_at for item in approvals).isoformat()

        decision = interrupt(
            {
                "type": "approval",
                "request_nos": state.get("request_nos") or [],
                "approval_ids": state.get("approval_ids") or [],
                "risk_level": policy.get("risk_level", 0),
                "violations": policy.get("violations") or [],
                "expires_at": expires_at,
            }
        )
        if not isinstance(decision, dict) or "decision" not in decision:
            raise ValueError("审批恢复值必须是 {'decision': 'approved'|'rejected'|'timeout'}")

        outcome = str(decision["decision"])
        if outcome not in {"approved", "rejected", "timeout"}:
            raise ValueError(f"非法审批决策：{outcome}")

        # 2) 恢复后落库（CAS，重复处理显式冲突）
        if factory is not None and task_id is not None and settings is not None:
            approver = decision.get("approver_id")
            async with wf.transaction(factory) as session:
                await wf.decide_task(
                    session,
                    task_id=task_id,
                    decision=outcome,
                    approver_id=approver if isinstance(approver, int) and approver > 0 else None,
                    comment=str(decision.get("comment") or ""),
                    now=wf.business_now(settings),
                )

        logger.info(
            "agent.approval_received",
            extra={"event": "approval", "task_id": state.get("task_id"), "status": outcome},
        )
        return {"approval": dict(decision)}

    return approve
