"""图结构单测：条件边路由（纯函数，不依赖数据库与 MCP）。

端到端的澄清/审批/执行行为在 tests/integration/test_graph_approval.py，
本文件只锁定路由表本身，避免节点实现变化时悄悄改掉分支语义。
"""

from __future__ import annotations

from typing import Any

from app.agent.graph import (
    route_after_approve,
    route_after_decide,
    route_after_execute,
    route_after_request,
    route_after_validate,
)
from app.agent.nodes.execution import derive_status

MAX_ROUNDS = 2


def state(**kwargs: Any) -> Any:
    return dict(kwargs)


def route_validate(**kwargs: Any) -> str:
    return route_after_validate(state(**kwargs), max_clarify_rounds=MAX_ROUNDS)


def test_unknown_intent_goes_to_finalize() -> None:
    assert route_validate(intent="unknown", drafts=[]) == "finalize"


def test_missing_fields_go_to_clarify() -> None:
    assert (
        route_validate(
            intent="permission_request",
            drafts=[{"type": "permission"}],
            missing_fields=["permission.target_user"],
            clarify_rounds=0,
        )
        == "clarify"
    )


def test_clarify_round_limit_goes_to_finalize() -> None:
    assert (
        route_validate(
            intent="permission_request",
            drafts=[{"type": "permission"}],
            missing_fields=["permission.target_user"],
            clarify_rounds=MAX_ROUNDS,
        )
        == "finalize"
    )


def test_complete_draft_goes_to_retrieve() -> None:
    assert (
        route_validate(intent="resource_request", drafts=[{"type": "resource"}], missing_fields=[])
        == "retrieve"
    )


def test_deny_goes_to_finalize() -> None:
    assert route_after_decide(state(policy={"decision": "deny"})) == "finalize"
    assert route_after_decide(state(policy={"decision": "need_approval"})) == "request"
    assert route_after_decide(state(policy={"decision": "allow"})) == "request"


def test_need_approval_routes_to_approve() -> None:
    assert route_after_request(state(policy={"decision": "need_approval"})) == "approve"
    assert route_after_request(state(policy={"decision": "allow"})) == "execute"


def test_rejected_approval_skips_execution() -> None:
    assert route_after_approve(state(approval={"decision": "approved"})) == "execute"
    assert route_after_approve(state(approval={"decision": "rejected"})) == "finalize"
    assert route_after_approve(state(approval={"decision": "timeout"})) == "finalize"


def test_failed_step_skips_verify() -> None:
    assert route_after_execute(state(step_results=[{"ok": True}])) == "verify"
    assert route_after_execute(state(step_results=[{"ok": True}, {"ok": False}])) == "finalize"
    assert route_after_execute(state(step_results=[])) == "finalize"


def _success_state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "intent": "resource_request",
        "drafts": [{"type": "resource"}],
        "step_results": [{"ok": True}],
    }
    base.update(overrides)
    return base


def test_verified_false_marks_task_failed() -> None:
    """回读校验未通过时不能宣告成功。"""
    status, error = derive_status(_success_state(verified=False))

    assert status == "failed"
    assert error == {"code": "VERIFY_FAILED", "message": "执行结果回读校验未通过"}


def test_verified_true_marks_task_succeeded() -> None:
    status, error = derive_status(_success_state(verified=True))

    assert status == "succeeded"
    assert error is None


def test_missing_verified_keeps_previous_behavior() -> None:
    """未跑校验（字段缺失）保持原行为，避免影响非执行路径的状态推导。"""
    status, error = derive_status(_success_state())

    assert status == "succeeded"
    assert error is None
