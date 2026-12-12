from __future__ import annotations

from app.agent.llm.extraction import IntentExtraction
from app.agent.llm.rule_based import RuleBasedLLM

SAMPLE_MIXED = "帮我给项目 A 申请一台 4 核 8G 的测试服务器，并给项目组成员开通访问权限"
SAMPLE_PERMISSION = "给 carol 开通项目 B 的部署权限，只到月底"
SAMPLE_DEPLOY = "把项目 C 的 order-service 部署到 staging，版本 v1.4.2"


async def extract(text: str) -> IntentExtraction:
    return await RuleBasedLLM().structured(system="", user=text, schema=IntentExtraction)


async def test_mixed_request_splits_into_two_drafts() -> None:
    result = await extract(SAMPLE_MIXED)

    assert result.intent == "mixed_request"
    assert result.project_code == "proj-a"
    assert [item.type for item in result.requests] == ["resource", "permission"]

    resource = result.requests[0].payload
    assert resource["cpu"] == 4
    assert resource["memory_gb"] == 8
    assert resource["env"] == "staging"
    assert resource["count"] == 1

    permission = result.requests[1].payload
    assert "resource.access" in permission["codes"]
    assert permission["target_user"] == "项目组成员"


async def test_permission_request_is_not_treated_as_deploy() -> None:
    result = await extract(SAMPLE_PERMISSION)

    assert result.intent == "permission_request"
    assert len(result.requests) == 1
    payload = result.requests[0].payload
    assert payload["target_user"] == "carol"
    assert payload["codes"] == ["deploy.trigger"]
    assert payload["expires_at"].endswith("23:59:59+00:00")


async def test_deploy_request_parses_service_env_and_version() -> None:
    result = await extract(SAMPLE_DEPLOY)

    assert result.intent == "deploy_request"
    assert result.project_code == "proj-c"
    payload = result.requests[0].payload
    assert payload["service_name"] == "order-service"
    assert payload["env"] == "staging"
    assert payload["version"] == "v1.4.2"


async def test_deploy_to_prod_is_detected() -> None:
    result = await extract("把项目 C 的 payment-service 部署到生产，版本 v0.9.4，回滚版本 v0.9.3")

    payload = result.requests[0].payload
    assert payload["env"] == "prod"
    assert payload["version"] == "v0.9.4"
    assert payload["rollback_version"] == "v0.9.3"


async def test_deploy_without_version_leaves_field_empty() -> None:
    result = await extract("把项目 C 的 order-service 部署到生产")

    assert "version" not in result.requests[0].payload


async def test_unrelated_input_is_unknown() -> None:
    result = await extract("今天天气怎么样")

    assert result.intent == "unknown"
    assert result.requests == []
    assert result.confidence < 0.5


async def test_query_phrase_is_not_misread_as_application() -> None:
    result = await extract("查询项目 A 有哪些资源")

    assert result.intent == "query"
    assert result.requests == []


async def test_disk_capacity_is_not_parsed_as_memory() -> None:
    result = await extract("给项目 A 申请一台 4 核 8G 内存 200G 磁盘的服务器")

    payload = result.requests[0].payload
    assert payload["memory_gb"] == 8
    assert payload["disk_gb"] == 200
