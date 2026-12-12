"""gather 节点单测：只读取证、失败降级与无凭据时的跳过逻辑。"""

from __future__ import annotations

from typing import Any

from app.agent.nodes.context import make_gather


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
    assert checks["check_quota"] == {"fits": True}
    assert checks["query_deployment"] == {"fits": True}
    assert checks["check_permission"] == {"fits": True}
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
