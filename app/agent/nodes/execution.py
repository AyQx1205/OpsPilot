"""执行与收尾阶段：execute / verify / finalize。

阶段六起 `execute` 真实调用 MCP 写工具，并写 `executions` 幂等台账：

1. 执行前重跑策略引擎并断言审批状态（fail-closed）；
2. 每个步骤先查台账：已 succeeded 的直接复用，不重复产生副作用；
3. 台账以 `idempotency_key` 唯一约束兜底，MCP 侧用同一个键做重放保护；
4. 单步失败即停止后续步骤，剩余步骤不执行。

`verify` 通过 MCP 只读工具回读真实结果，失败只降级为 `verified=False`，不回滚已执行操作。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Coroutine
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.nodes.context import make_gather
from app.agent.state import OpsState, StepResult
from app.core.ids import idempotency_key as make_idempotency_key
from app.db.models.enums import ExecutionStatus, RequestStatus
from app.db.repositories.workflow import mark_request_status
from app.mcp.schemas import ERROR_CODES
from app.services import lease_service
from app.services import workflow_service as wf

logger = logging.getLogger(__name__)

NodeFn = Callable[[OpsState], Coroutine[Any, Any, dict[str, Any]]]
SessionFactory = async_sessionmaker[AsyncSession]
MAX_STEP_ATTEMPTS = 2

TOOL_BY_TYPE: dict[str, str] = {
    "resource": "create_resource_request",
    "permission": "grant_permission",
    "deploy": "trigger_deploy",
}


class ToolClient(Protocol):
    """只依赖最小能力，便于单测注入假客户端（与 gather 节点同一协议）。"""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


def _task_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value:
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


def _permission_target_id(
    state: OpsState, target_user: Any, draft_index: int | None = None
) -> int | None:
    checks = (state.get("tool_context") or {}).get("checks") or {}
    sources = []
    if draft_index is not None:
        sources.append(checks.get(f"{draft_index}:query_project_members"))
    # 兼容早期未按 draft 下标分键的写法
    sources.append(checks.get("query_project_members"))
    for source in sources:
        for item in (source or {}).get("items") or []:
            if item.get("username") == target_user and isinstance(item.get("user_id"), int):
                return int(item["user_id"])
    return None


def _step_arguments(
    state: OpsState, draft: Any, request_id: int | None, draft_index: int | None = None
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """返回 (工具名, 入参, 预置错误)。"""
    tool = TOOL_BY_TYPE.get(draft["type"], "unknown")
    payload = dict(draft["payload"])
    actor = state.get("user_id")
    project_id = state.get("project_id")
    if not isinstance(actor, int) or not isinstance(project_id, int):
        return tool, None, {"code": "EXECUTION_CONTEXT_MISSING", "message": "缺少执行所需的身份或项目"}
    if request_id is None:
        return tool, None, {
            "code": "REQUEST_MISSING",
            "message": "缺少已审批的申请单 ID，拒绝执行",
        }

    if draft["type"] == "resource":
        return tool, {
            "actor": actor,
            "request_id": request_id,
            "project_id": project_id,
            "resource_type": payload.get("resource_type", "vm"),
            "cpu": payload.get("cpu"),
            "memory_gb": payload.get("memory_gb"),
            "disk_gb": payload.get("disk_gb") or 100,
            "count": payload.get("count") or 1,
            "env": payload.get("env", "staging"),
        }, None

    if draft["type"] == "permission":
        target_id = _permission_target_id(state, payload.get("target_user"), draft_index)
        if target_id is None:
            return tool, None, {
                "code": "TARGET_NOT_MEMBER",
                "message": f"无法解析被授权人 {payload.get('target_user')} 的用户 ID",
            }
        args: dict[str, Any] = {
            "actor": actor,
            "request_id": request_id,
            "project_id": project_id,
            "user_id": target_id,
            "codes": list(payload.get("codes") or []),
        }
        if payload.get("expires_at"):
            args["expires_at"] = payload["expires_at"]
        return tool, args, None

    if draft["type"] == "deploy":
        return tool, {
            "actor": actor,
            "project_id": project_id,
            "service_name": payload.get("service_name"),
            "env": payload.get("env"),
            "version": payload.get("version"),
            "change_id": request_id,
        }, None

    return tool, None, {"code": "UNSUPPORTED_STEP", "message": f"不支持执行 {draft['type']}"}


def build_plan(state: OpsState) -> list[dict[str, Any]]:
    """把申请草稿编译成执行计划；幂等键在此一次性算定。"""
    task_id = str(state.get("task_id") or "")
    request_ids = [item for item in (state.get("request_ids") or []) if isinstance(item, int)]
    plan: list[dict[str, Any]] = []
    for index, draft in enumerate(state.get("drafts") or []):
        step_no = index + 1
        request_id = request_ids[index] if index < len(request_ids) else None
        tool, args, error = _step_arguments(state, draft, request_id, index)
        key = make_idempotency_key(task_id, step_no, tool, args or {})
        if args is not None:
            args["idempotency_key"] = key
        plan.append(
            {
                "step_no": step_no,
                "tool": tool,
                "type": draft["type"],
                "args": args or {},
                "request_id": request_id,
                "idempotency_key": key,
                "error": error,
            }
        )
    return plan


def _failed(
    step: dict[str, Any], code: str, message: str, *, uncertain: bool = False
) -> StepResult:
    error: dict[str, Any] = {"code": code, "message": message}
    if uncertain:
        error["uncertain"] = True
    return {
        "step_no": step["step_no"],
        "tool": step["tool"],
        "ok": False,
        "idempotency_key": step["idempotency_key"],
        "data": None,
        "error": error,
    }


async def _run_step(
    factory: SessionFactory,
    tool_client: Any,
    *,
    task_id: uuid.UUID,
    step: dict[str, Any],
    settings: Any,
    lease_token: str | None = None,
) -> StepResult:
    key = str(step["idempotency_key"])
    args = dict(step["args"])
    async with wf.transaction(factory) as session:
        execution = await wf.claim_step(
            session,
            task_id=task_id,
            request_id=step["request_id"],
            step_no=int(step["step_no"]),
            tool=str(step["tool"]),
            key=key,
            args=args,
            expected_lease_token=lease_token,
        )
        if execution.status.value == "succeeded" and execution.response_payload is not None:
            replay = dict(execution.response_payload)
            logger.info(
                "agent.step_replayed",
                extra={"event": "execute", "task_id": str(task_id), "status": step["step_no"]},
            )
            return {
                "step_no": step["step_no"],
                "tool": step["tool"],
                "ok": True,
                "idempotency_key": key,
                "data": {**replay, "replayed": True},
                "error": None,
            }

    attempt = 0
    last_error: Exception | None = None
    while attempt < MAX_STEP_ATTEMPTS:
        attempt += 1
        try:
            data = await tool_client.call_tool(str(step["tool"]), args)
        except Exception as exc:  # 业务错误不重试，连接类错误最多重试一次
            last_error = exc
            code = str(getattr(exc, "code", type(exc).__name__))
            retryable = ERROR_CODES.get(code, False) or code == "MCP_UNAVAILABLE"
            if retryable and attempt < MAX_STEP_ATTEMPTS:
                continue
            async with wf.transaction(factory) as session:
                execution = await wf.claim_step(
                    session,
                    task_id=task_id,
                    request_id=step["request_id"],
                    step_no=int(step["step_no"]),
                    tool=str(step["tool"]),
                    key=key,
                    args=args,
                    expected_lease_token=lease_token,
                )
                # 传输超时/连接中断等结果不确定：可能已提交副作用，标记 unknown
                uncertain = code in {"MCP_UNAVAILABLE", "EXECUTION_TIMEOUT"} or (
                    "timeout" in code.lower()
                )
                await wf.finish_step(
                    session,
                    execution=execution,
                    ok=False,
                    code="EXECUTION_UNKNOWN" if uncertain else code,
                    message=str(exc),
                    now=wf.business_now(settings),
                    status=ExecutionStatus.UNKNOWN if uncertain else None,
                )
                if isinstance(step["request_id"], int) and not uncertain:
                    await mark_request_status(
                        session, [step["request_id"]], RequestStatus.FAILED
                    )
            return _failed(
                step, "EXECUTION_UNKNOWN" if uncertain else code, str(exc), uncertain=uncertain
            )

        async with wf.transaction(factory) as session:
            execution = await wf.claim_step(
                session,
                task_id=task_id,
                request_id=step["request_id"],
                step_no=int(step["step_no"]),
                tool=str(step["tool"]),
                key=key,
                args=args,
                expected_lease_token=lease_token,
            )
            await wf.finish_step(
                session,
                execution=execution,
                ok=True,
                data=data,
                now=wf.business_now(settings),
            )
            if isinstance(step["request_id"], int):
                await mark_request_status(
                    session,
                    [step["request_id"]],
                    RequestStatus.SUCCEEDED,
                    now=wf.business_now(settings),
                )
        return {
            "step_no": step["step_no"],
            "tool": step["tool"],
            "ok": True,
            "idempotency_key": key,
            "data": data,
            "error": None,
        }

    code = str(getattr(last_error, "code", "EXECUTION_FAILED"))
    return _failed(step, code, str(last_error))


def make_execute(factory: SessionFactory | None, settings: Any, tool_client: Any) -> NodeFn:
    async def execute(state: OpsState) -> dict[str, Any]:
        # 租约 token 由 runner 写入 contextvar，节点签名保持与其它节点一致
        lease_token = lease_service.CURRENT_LEASE_TOKEN.get()
        task_id = _task_uuid(state.get("task_id"))
        if factory is None or settings is None or task_id is None:
            return {
                "step_results": [],
                "abort_reason": {
                    "code": "EXECUTION_CONTEXT_MISSING",
                    "message": "缺少数据库会话或任务 ID，无法执行",
                },
            }
        if tool_client is None:
            return {
                "step_results": [],
                "abort_reason": {
                    "code": "MCP_UNAVAILABLE",
                    "message": "MCP 工具客户端不可用，拒绝在不可验证的情况下执行",
                },
            }

        # 1) 执行前重新取证并判定策略（审批期间配额/部署状态可能变化），再断言审批
        try:
            refreshed = await make_gather(tool_client)(state)
            fresh_state = {
                **state,
                "tool_context": refreshed.get("tool_context") or {},
            }
            async with wf.transaction(factory) as session:
                fresh = await wf.evaluate_task(session, state=fresh_state, settings=settings)
                await wf.assert_executable(session, task_id=task_id, policy=fresh)
        except wf.ExecutionBlocked as exc:
            logger.warning(
                "agent.execute_blocked",
                extra={"event": "execute", "task_id": str(task_id), "error_code": exc.code},
            )
            return {
                "step_results": [],
                "abort_reason": {"code": exc.code, "message": exc.message},
            }
        except Exception:
            logger.exception(
                "agent.execute_precheck_failed",
                extra={"event": "execute", "task_id": str(task_id)},
            )
            return {
                "step_results": [],
                "abort_reason": {
                    "code": "POLICY_ENGINE_ERROR",
                    "message": "执行前策略复核异常，按 fail-closed 中止",
                },
            }

        # 2) 逐步骤执行，失败即停止后续步骤
        plan = build_plan(state)
        results: list[StepResult] = []
        for step in plan:
            if step.get("error"):
                error = step["error"]
                results.append(_failed(step, str(error["code"]), str(error["message"])))
                if isinstance(step["request_id"], int):
                    async with wf.transaction(factory) as session:
                        await mark_request_status(
                            session, [step["request_id"]], RequestStatus.FAILED
                        )
                break
            result = await _run_step(
                factory,
                tool_client,
                task_id=task_id,
                step=step,
                settings=settings,
                lease_token=lease_token,
            )
            results.append(result)
            if not result["ok"]:
                break

        logger.info(
            "agent.execute_done",
            extra={
                "event": "execute",
                "task_id": str(task_id),
                "status": sum(1 for item in results if item["ok"]),
            },
        )
        return {"execution_plan": plan, "step_results": results}

    return execute


async def _verify_step(tool_client: Any, step: dict[str, Any], state: OpsState) -> bool:
    data = step.get("data") or {}
    actor = state.get("user_id")
    project_id = state.get("project_id")
    draft_type = step.get("type")
    if draft_type == "resource":
        codes = list(data.get("codes") or [])
        payload = await tool_client.call_tool(
            "query_resource",
            {"actor": actor, "project_id": project_id, "status": "allocated", "limit": 50},
        )
        allocated = {
            item.get("code") for item in payload.get("items", []) if item.get("status") == "allocated"
        }
        return bool(codes) and all(code in allocated for code in codes)
    if draft_type == "permission":
        # 幂等重放时工具返回 skipped，仍算"权限已就绪"
        requested: set[str] = {
            str(code) for code in (step.get("args") or {}).get("codes") or []
        }
        granted_codes: set[str] = {
            str(item.get("code"))
            for item in data.get("granted") or []
            if isinstance(item, dict)
        }
        skipped_codes: set[str] = {str(code) for code in data.get("skipped") or []}
        return bool(requested) and requested.issubset(granted_codes | skipped_codes)
    if draft_type == "deploy":
        version = data.get("accepted_version")
        deployment = await tool_client.call_tool(
            "query_deployment",
            {
                "actor": actor,
                "project_id": project_id,
                "service_name": (step.get("args") or {}).get("service_name"),
                "env": (step.get("args") or {}).get("env"),
            },
        )
        items = deployment.get("items") or []
        return bool(items) and items[0].get("current_version") == version
    return False


def make_verify(tool_client: Any) -> NodeFn:
    async def verify(state: OpsState) -> dict[str, Any]:
        if tool_client is None:
            return {"verified": False}
        plans = state.get("execution_plan") or []
        results = state.get("step_results") or []
        verified = True
        for plan, result in zip(plans, results, strict=False):
            if not result.get("ok"):
                verified = False
                break
            step = {**plan, "data": result.get("data")}
            try:
                ok = await _verify_step(tool_client, step, state)
            except Exception as exc:
                logger.warning(
                    "agent.verify_failed",
                    extra={"event": "verify", "error_code": type(exc).__name__},
                )
                ok = False
            if not ok:
                verified = False
                break
        logger.info(
            "agent.verify_done",
            extra={
                "event": "verify",
                "task_id": state.get("task_id"),
                "status": "ok" if verified else "degraded",
            },
        )
        return {"verified": verified}

    return verify


def derive_status(state: OpsState) -> tuple[str, dict[str, Any] | None]:
    """把状态机事实映射为任务终态。deny/rejected 统一记为 failed + error_code。"""
    if state.get("intent") == "unknown" or not state.get("drafts"):
        return "failed", {"code": "INTENT_UNRESOLVED", "message": "未能识别出可执行的运维申请"}
    if state.get("missing_fields"):
        return "failed", {
            "code": "CLARIFY_EXHAUSTED",
            "message": "参数追问次数已用尽，仍未补齐必要信息",
        }

    policy = state.get("policy", {})
    if policy.get("decision") == "deny":
        codes = [item.get("code") for item in policy.get("violations", []) if item.get("fatal")]
        return "failed", {
            "code": str(codes[0]) if codes else "POLICY_DENIED",
            "message": "策略引擎拒绝执行",
        }

    abort = state.get("abort_reason")
    if abort:
        return "failed", {"code": abort.get("code"), "message": abort.get("message")}

    approval = state.get("approval", {})
    decision = approval.get("decision")
    if decision == "rejected":
        return "failed", {"code": "APPROVAL_REJECTED", "message": "审批被拒绝"}
    if decision == "timeout":
        return "failed", {"code": "APPROVAL_TIMEOUT", "message": "审批超时未处理"}

    step_results = state.get("step_results", [])
    if any(not item.get("ok") for item in step_results):
        failed = next(item for item in step_results if not item.get("ok"))
        error = failed.get("error") or {}
        if error.get("uncertain"):
            # 结果不确定：可能已提交副作用，不能声称失败/回滚，交人工核对
            return "failed", {
                "code": "EXECUTION_UNKNOWN",
                "message": str(error.get("message") or "执行结果不确定，需人工核对"),
            }
        return "failed", {
            "code": str(error.get("code") or "EXECUTION_FAILED"),
            "message": str(error.get("message") or "工具执行失败"),
        }
    if not step_results:
        return "failed", {"code": "NOTHING_EXECUTED", "message": "没有可执行的步骤"}
    # 回读校验未通过时不得宣告成功（失败方向 fail-closed）
    if state.get("verified") is False:
        return "failed", {
            "code": "VERIFY_FAILED",
            "message": "执行结果回读校验未通过",
        }
    return "succeeded", None


def compose_answer(state: OpsState, status: str, error: dict[str, Any] | None) -> str:
    lines = [f"意图：{state.get('intent', 'unknown')}"]
    request_nos = state.get("request_nos", [])
    if request_nos:
        lines.append("申请单：" + "、".join(request_nos))

    policy = state.get("policy", {})
    if policy:
        lines.append(f"策略判定：{policy.get('decision')}（风险等级 {policy.get('risk_level', 0)}）")
        for violation in policy.get("violations", []):
            mark = "阻断项" if violation.get("fatal", True) else "提示项"
            lines.append(f"{mark}：{violation.get('code')} · {violation.get('message')}")
        if policy.get("cited_chunks"):
            lines.append("引用条款：" + "、".join(policy["cited_chunks"]))

    approval = state.get("approval", {})
    if approval:
        comment = approval.get("comment") or "无"
        lines.append(f"审批：{approval.get('decision')}（意见：{comment}）")

    for item in state.get("step_results", []):
        mark = "成功" if item.get("ok") else "失败"
        lines.append(f"执行步骤 {item.get('step_no')}（{item.get('tool')}）：{mark}")
    if state.get("step_results"):
        lines.append(f"结果回读：{'一致' if state.get('verified') else '未通过或未校验'}")

    if error is not None:
        lines.append(f"失败原因：{error.get('code')} · {error.get('message')}")
    if status == "failed" and state.get("intent") == "unknown":
        lines.append("可以补充项目、资源规格、版本等信息后重新提交。")
    lines.append(f"最终状态：{status}")
    return "\n".join(lines)


async def finalize(state: OpsState) -> dict[str, Any]:
    status, error = derive_status(state)
    answer = compose_answer(state, status, error)
    logger.info(
        "agent.finalize",
        extra={"event": "finalize", "task_id": state.get("task_id")},
    )
    payload: dict[str, Any] = {"status": status, "final_answer": answer}
    if error is not None:
        payload["errors"] = [error]
    return payload
