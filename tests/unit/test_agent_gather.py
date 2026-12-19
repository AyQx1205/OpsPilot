"""gather 节点单测：只读取证、失败降级与无凭据时的跳过逻辑。"""

from __future__ import annotations

from typing import Any

from app.agent.nodes.context import make_gather
from app.services.workflow_service import build_evidence


class FakeClient:
    def __init__(self, failures: set[str] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.failures = failures or set()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name in self.failures:
            raise RuntimeError(f"{name} 不可用")
        if name == "query_project_members":
            return {
                "items": [
                    {"user_id": 3, "username": "carol", "role": "developer", "joined_at": None}
                ],
                "total": 1,
            }
        return {"fits": True}


async def test_gather_skips_when_no_project_or_client() -> None:
    client = FakeClient()
    node = make_gather(client)
    assert await node({"user_id": 1, "drafts": [{"type": "resource", "payload": {}}]}) == {
        "tool_context": {}
    }
    assert client.calls == []


async def test_gather_collects_quota_deploy_and_permission() -> None:
    client = FakeClient()
    node = make_gather(client)
    state = {
        "task_id": "t-1",
        "user_id": 1,
        "project_id": 7,
        "drafts": [
            {"type": "resource", "payload": {"resource_type": "vm", "cpu": 4, "memory_gb": 8}},
            {"type": "deploy", "payload": {"service_name": "order-service", "env": "staging"}},
            {"type": "permission", "payload": {"target_user": "carol", "codes": ["deploy.request"]}},
        ],
    }
    result = await node(state)
    checks = result["tool_context"]["checks"]
    assert checks["0:check_quota"] == {"fits": True}
    assert checks["1:query_deployment"] == {"fits": True}
    assert checks["2:query_project_members"]["total"] == 1
    assert checks["2:check_permission"] == {"fits": True}
    assert result["tool_context"]["errors"] == []

    called = {name for name, _ in client.calls}
    assert called == {"check_quota", "query_deployment", "query_project_members", "check_permission"}
    permission_args = next(args for name, args in client.calls if name == "check_permission")
    assert permission_args["user_id"] == 3
    assert permission_args["permission_codes"] == ["deploy.request"]


async def test_gather_records_errors_without_raising() -> None:
    client = FakeClient(failures={"query_deployment"})
    node = make_gather(client)
    state = {
        "user_id": 1,
        "project_id": 7,
        "drafts": [{"type": "deploy", "payload": {"service_name": "order-service", "env": "prod"}}],
    }
    result = await node(state)
    context = result["tool_context"]
    assert context["checks"] == {}
    assert context["errors"][0]["tool"] == "query_deployment"
    assert context["errors"][0]["code"] == "RuntimeError"


async def test_gather_flags_unknown_target_member() -> None:
    client = FakeClient()
    node = make_gather(client)
    state = {
        "user_id": 1,
        "project_id": 7,
        "drafts": [{"type": "permission", "payload": {"target_user": "nobody", "codes": ["a.b"]}}],
    }
    context = (await node(state))["tool_context"]
    assert context["errors"][0]["code"] == "TARGET_NOT_MEMBER"
    assert context["errors"][0]["draft_index"] == 0


async def test_gather_scopes_multiple_resource_drafts() -> None:
    """两个资源 draft 必须各自取证，不能用后一个覆盖前一个。"""

    class QuotaClient:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if name == "check_quota":
                return {"requested_cpu": arguments["requested_cpu"], "fits": True}
            return {}

    state = {
        "user_id": 1,
        "project_id": 7,
        "drafts": [
            {"type": "resource", "payload": {"cpu": 4, "memory_gb": 8}},
            {"type": "resource", "payload": {"cpu": 16, "memory_gb": 32}},
        ],
    }
    checks = (await make_gather(QuotaClient())(state))["tool_context"]["checks"]

    assert checks["0:check_quota"]["requested_cpu"] == 4
    assert checks["1:check_quota"]["requested_cpu"] == 16

    evidence = build_evidence({**state, "tool_context": {"checks": checks}})
    assert evidence.quota[0]["requested_cpu"] == 4
    assert evidence.quota[1]["requested_cpu"] == 16


async def test_execute_refreshes_evidence_before_precheck(
    monkeypatch: Any,
) -> None:
    """执行前必须重新取证，不能用审批前的旧快照。"""
    from contextlib import asynccontextmanager

    from app.agent.nodes import execution as execution_nodes
    from app.services import workflow_service as wf

    class FreshClient:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if name == "check_quota":
                return {"requested_cpu": arguments.get("requested_cpu"), "fits": False}
            return {}

    captured: dict[str, Any] = {}

    @asynccontextmanager
    async def fake_transaction(factory: Any) -> Any:
        yield object()

    async def fake_evaluate(session: Any, *, state: dict[str, Any], settings: Any) -> dict[str, Any]:
        captured["tool_context"] = state.get("tool_context")
        return {"decision": "allow", "risk_level": 2, "violations": []}

    async def fake_assert(session: Any, *, task_id: Any, policy: Any) -> None:
        raise wf.ExecutionBlocked("QUOTA_EXCEEDED", "配额不足")

    async def fake_load(
        factory: Any, *, task_id: Any, state: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[int], int, dict[str, Any] | None]:
        return (
            [
                {
                    "type": "resource",
                    "payload": {
                        "resource_type": "vm",
                        "cpu": 4,
                        "memory_gb": 8,
                        "disk_gb": 100,
                        "count": 1,
                        "env": "staging",
                        "zone": None,
                    },
                }
            ],
            [10],
            1,
            None,
        )

    monkeypatch.setattr(execution_nodes.wf, "transaction", fake_transaction)
    monkeypatch.setattr(execution_nodes.wf, "evaluate_task", fake_evaluate)
    monkeypatch.setattr(execution_nodes.wf, "assert_executable", fake_assert)
    monkeypatch.setattr(execution_nodes, "_load_canonical_drafts", fake_load)

    state = {
        "task_id": "11111111-1111-1111-1111-111111111111",
        "user_id": 1,
        "project_id": 7,
        "drafts": [
            {
                "type": "resource",
                "payload": {"cpu": 4, "memory_gb": 8},
                "depends_on_index": None,
            }
        ],
        "tool_context": {"checks": {"0:check_quota": {"fits": True}}},
        "policy": {"decision": "allow"},
    }

    result = await execution_nodes.make_execute(object(), object(), FreshClient())(state)

    assert result["abort_reason"]["code"] == "QUOTA_EXCEEDED"
    assert captured["tool_context"]["checks"]["0:check_quota"]["fits"] is False
    # 原状态不被就地修改
    assert state["tool_context"]["checks"]["0:check_quota"]["fits"] is True
