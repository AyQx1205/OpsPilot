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
