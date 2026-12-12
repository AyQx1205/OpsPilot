"""按域拆分的 MCP 工具实现，统一通过 `register(server)` 挂到 FastMCP 实例。"""

from app.mcp.server.tools import audit, deploy, permission, resource

__all__ = ["audit", "deploy", "permission", "resource"]
