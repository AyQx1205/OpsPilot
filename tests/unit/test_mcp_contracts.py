"""MCP 契约与规则单测：工具数量、入参 schema 一致性、角色/越级规则。"""

from __future__ import annotations

import pytest

from app.db.models.enums import UserRole
from app.mcp.client.schemas import (
    ALL_TOOLS,
    ERROR_CODES,
    READ_TOOLS,
    TOOL_INPUT_MODELS,
    WRITE_TOOLS,
)
from app.mcp.server.app import mcp
from app.mcp.server.guard import (
    CODE_MIN_ROLE,
    ROLE_CAPABILITIES,
    ROLE_RANK,
    ToolFailure,
    ensure_no_escalation,
)


async def test_server_exposes_exactly_ten_tools() -> None:
    tools = await mcp.list_tools()
    names = sorted(tool.name for tool in tools)
    assert names == sorted(ALL_TOOLS)
    assert len(names) == 10
    assert sorted(READ_TOOLS + WRITE_TOOLS) == sorted(ALL_TOOLS)


async def test_tool_input_schema_matches_shared_contract() -> None:
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for name, model in TOOL_INPUT_MODELS.items():
        schema = tools[name].inputSchema
        properties = set(schema.get("properties", {}))
        assert properties == set(model.model_fields), f"{name} 字段不一致"
        required = set(schema.get("required", []))
        expected = {
            field for field, info in model.model_fields.items() if info.is_required()
        }
        assert required == expected, f"{name} 必填字段不一致"


def test_error_codes_cover_documented_set() -> None:
    assert ERROR_CODES["INVALID_ARGUMENT"] is False
    assert ERROR_CODES["PERMISSION_DENIED"] is False
    assert ERROR_CODES["CHANGE_NOT_APPROVED"] is False
    assert ERROR_CODES["INTERNAL_ERROR"] is True


def test_role_rank_is_strictly_ordered() -> None:
    assert (
        ROLE_RANK[UserRole.OWNER]
        > ROLE_RANK[UserRole.MAINTAINER]
        > ROLE_RANK[UserRole.DEVELOPER]
        > ROLE_RANK[UserRole.VIEWER]
    )


def test_every_capability_declares_minimum_role() -> None:
    for capabilities in ROLE_CAPABILITIES.values():
        for code in capabilities:
            assert code in CODE_MIN_ROLE, code


def test_owner_can_grant_every_configured_code() -> None:
    ensure_no_escalation(UserRole.OWNER, list(CODE_MIN_ROLE))


def test_maintainer_cannot_grant_owner_only_code() -> None:
    with pytest.raises(ToolFailure) as excinfo:
        ensure_no_escalation(UserRole.MAINTAINER, ["perm.grant"])
    assert excinfo.value.code == "ESCALATION_FORBIDDEN"


def test_viewer_role_has_only_read_capability() -> None:
    assert ROLE_CAPABILITIES[UserRole.VIEWER] == frozenset({"resource.access"})
    assert "deploy.trigger" not in ROLE_CAPABILITIES[UserRole.DEVELOPER]
