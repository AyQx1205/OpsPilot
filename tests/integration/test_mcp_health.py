"""MCP /healthz 与认证边界的真实 ASGI 测试（不启动 MCP 会话生命周期）。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.mcp.server.app import create_http_app

pytestmark = pytest.mark.integration


async def _client(settings: Any) -> httpx.AsyncClient:
    app = create_http_app(settings)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://mcp.test")


async def test_healthz_is_public_and_does_not_leak_tokens(settings: Any) -> None:
    token = settings.mcp_service_token.get_secret_value()
    async with await _client(settings) as client:
        response = await client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "service": "opspilot-mcp"}
        assert token not in response.text


async def test_business_paths_still_require_service_token(settings: Any) -> None:
    token = settings.mcp_service_token.get_secret_value()
    async with await _client(settings) as client:
        unauthenticated = await client.get("/mcp")
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["code"] == "UNAUTHORIZED"
        assert token not in unauthenticated.text

        # 任意非健康路径同样受保护
        other = await client.get("/business")
        assert other.status_code == 401

        # 正确服务令牌通过认证边界；未知路径由 ASGI 应用返回 404（不是 401）
        authenticated = await client.get(
            "/business", headers={"Authorization": f"Bearer {token}"}
        )
        assert authenticated.status_code == 404
        assert token not in authenticated.text
