"""客户端契约视图：与 `app.mcp.schemas` 同源，避免两端 schema 漂移。

契约测试会断言 MCP Server 实际暴露的 10 个工具及其入参字段与这里完全一致。
"""

from app.mcp.schemas import (
    ALL_TOOLS,
    ERROR_CODES,
    READ_TOOLS,
    TOOL_INPUT_MODELS,
    WRITE_TOOLS,
    CheckPermissionInput,
    CheckQuotaInput,
    CreateChangeRequestInput,
    CreateResourceRequestInput,
    GrantPermissionInput,
    QueryDeploymentInput,
    QueryOperationHistoryInput,
    QueryProjectMembersInput,
    QueryResourceInput,
    ToolErrorInfo,
    ToolMeta,
    ToolResponse,
    TriggerDeployInput,
)

__all__ = [
    "ALL_TOOLS",
    "ERROR_CODES",
    "READ_TOOLS",
    "TOOL_INPUT_MODELS",
    "WRITE_TOOLS",
    "CheckPermissionInput",
    "CheckQuotaInput",
    "CreateChangeRequestInput",
    "CreateResourceRequestInput",
    "GrantPermissionInput",
    "QueryDeploymentInput",
    "QueryOperationHistoryInput",
    "QueryProjectMembersInput",
    "QueryResourceInput",
    "ToolErrorInfo",
    "ToolMeta",
    "ToolResponse",
    "TriggerDeployInput",
]
