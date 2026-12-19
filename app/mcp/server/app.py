"""MCP Server 入口（FastMCP + streamable-http）。

- 生产/演示：`uvicorn app.mcp.server.app:create_http_app --factory --host 0.0.0.0 --port 8001`
- 单测：直接用 `mcp` 实例做内存会话，不走网络
传输层用 Bearer 服务令牌鉴权，业务层再用 actor 二次校验（见 guard.py）。
"""

from __future__ import annotations

import logging
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.mcp.server.tools import audit, deploy, permission, resource

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"

mcp: FastMCP = FastMCP(
    name="opspilot-ops",
    instructions="OpsPilot 模拟运维业务系统：资源、权限、部署与审计。所有写操作需要幂等键。",
    streamable_http_path=MCP_PATH,
)

resource.register(mcp)
permission.register(mcp)
deploy.register(mcp)
audit.register(mcp)


class ServiceTokenMiddleware:
    """校验 `Authorization: Bearer <MCP_SERVICE_TOKEN>`，只保证调用方是 OpsPilot 主应用。"""

    def __init__(self, app: ASGIApp, *, expected_token: str) -> None:
        self.app = app
        self.expected_token = expected_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") != HEALTH_PATH:
            provided = Headers(scope=scope).get("authorization")
            if provided != f"Bearer {self.expected_token}":
                response = JSONResponse(
                    {"code": "UNAUTHORIZED", "message": "MCP 服务令牌无效"}, status_code=401
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_http_app(settings: Settings | None = None) -> Any:
    """构造带令牌校验的 ASGI 应用（FastMCP 的 streamable-http 应用 + 中间件）。"""
    resolved = settings or get_settings()
    app: Any = mcp.streamable_http_app()

    async def healthz(_request: Any) -> JSONResponse:
        """存活探针：不访问数据库/Redis，也不泄露任何配置或令牌。"""
        return JSONResponse(
            {"status": "ok", "service": "opspilot-mcp"},
            status_code=200,
        )

    # 必须注册在实际 ASGI 应用上，供 Compose healthcheck 使用；
    # ServiceTokenMiddleware 对 /healthz 免认证，其余路径仍要求服务令牌。
    app.add_route(HEALTH_PATH, healthz, methods=["GET"])
    app.add_middleware(
        ServiceTokenMiddleware,
        expected_token=resolved.mcp_service_token.get_secret_value(),
    )
    return app


def main() -> None:
    settings = get_settings()
    configure_logging(settings)
    logger.info("mcp.server_started", extra={"event": "startup", "path": MCP_PATH})
    uvicorn.run(
        create_http_app(settings),
        host="0.0.0.0",
        port=8001,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
