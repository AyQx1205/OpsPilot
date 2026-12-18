"""真实 streamable-http 会话冒烟：令牌鉴权 + 工具清单 + 只读调用 + 越权拒绝。

与内存会话用例覆盖同一批断言，验证"协议层换传输不改行为"。
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
import uvicorn

from app.db.session import Database
from app.mcp.client.manager import MCPError, MCPToolClient
from app.mcp.server import database as mcp_database
from app.mcp.server.app import create_http_app
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration


async def test_streamable_http_session(settings: Any, clean_db: None) -> None:
    database = Database(settings)
    async with database.session() as session:
        await seed_all(session)
    mcp_database.use_session_factory(database.session_factory)

    config = uvicorn.Config(
        create_http_app(settings), host="127.0.0.1", port=0, log_level="warning"
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started, "MCP HTTP 服务未能在 10 秒内启动"
        port = server.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        async with httpx.AsyncClient(timeout=10) as http:
            unauthorized = await http.post(f"{base_url}/mcp", json={})
        assert unauthorized.status_code == 401

        client = MCPToolClient(
            url=f"{base_url}/mcp",
            token=settings.mcp_service_token.get_secret_value(),
            timeout=10,
            user_id=3,
            user_token_secret=settings.mcp_user_token_secret.get_secret_value(),
            user_token_ttl_seconds=settings.mcp_user_token_ttl_seconds,
        )
        try:
            names = await client.list_tools()
            assert len(names) == 10

            data = await client.call_tool(
                "query_resource",
                {"actor": 3, "resource_type": "vm", "status": "available"},
            )
            assert data["total"] == 5

            with pytest.raises(MCPError) as excinfo:
                await client.call_tool(
                    "query_project_members", {"actor": 3, "project_id": 2}
                )
            assert excinfo.value.code == "PERMISSION_DENIED"
        finally:
            await client.close()
    finally:
        server.should_exit = True
        await serve_task
        mcp_database.clear_session_factory()
        await database.dispose()
