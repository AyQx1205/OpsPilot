"""MCP 客户端：复用一条 streamable-http 会话，统一解析返回信封。"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from app.core.config import Settings, get_settings
from app.mcp.auth import mint_user_token

logger = logging.getLogger(__name__)


class MCPError(RuntimeError):
    """MCP 调用失败（连接不可用或工具返回 ok=false）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "MCP_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.details: dict[str, Any] = details or {}
        super().__init__(message)


def _envelope(result: Any) -> dict[str, Any]:
    """优先取 structuredContent，回退解析第一个 TextContent。"""
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise MCPError("MCP 返回内容无法解析", code="MCP_PROTOCOL_ERROR")


class MCPToolClient:
    """对 Agent 暴露 `call_tool(name, args) -> data`，内部维护会话与重连。"""

    def __init__(
        self,
        *,
        url: str,
        token: str,
        timeout: float = 10.0,
        attempts: int = 3,
        user_id: int | None = None,
        user_token_secret: str = "",
        user_token_ttl_seconds: int = 300,
    ) -> None:
        self.url = url
        self.token = token
        self.timeout = timeout
        self.attempts = max(attempts, 1)
        self.user_id = user_id
        self.user_token_secret = user_token_secret
        self.user_token_ttl_seconds = user_token_ttl_seconds
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(
        cls, settings: Settings | None = None, *, user_id: int | None = None
    ) -> MCPToolClient:
        resolved = settings or get_settings()
        return cls(
            url=resolved.mcp_server_url,
            token=resolved.mcp_service_token.get_secret_value(),
            timeout=resolved.mcp_timeout_seconds,
            user_id=user_id,
            user_token_secret=resolved.mcp_user_token_secret.get_secret_value(),
            user_token_ttl_seconds=resolved.mcp_user_token_ttl_seconds,
        )

    async def __aenter__(self) -> MCPToolClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def _ensure_session(self) -> ClientSession:
        async with self._lock:
            if self._session is not None:
                return self._session
            stack = AsyncExitStack()
            read, write, _ = await stack.enter_async_context(
                streamablehttp_client(
                    self.url,
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=self.timeout,
                )
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self._stack = stack
            self._session = session
            return session

    async def _drop_session(self) -> None:
        session, stack = self._session, self._stack
        self._session = None
        self._stack = None
        if session is not None:
            try:
                await session.__aexit__(None, None, None)
            except Exception:  # 关闭失败不影响下次重连
                logger.debug("mcp.session_close_failed")
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:
                logger.debug("mcp.stack_close_failed")

    async def close(self) -> None:
        await self._drop_session()

    async def list_tools(self) -> list[str]:
        session = await self._ensure_session()
        result = await session.list_tools()
        return [tool.name for tool in result.tools]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """调用工具并返回 `data`；业务失败抛 MCPError（不重试），连接问题重试。

        用户身份来自构造时绑定的 `user_id`（由任务记录提供），不从未经信任的
        调用参数推导；每次调用签发一枚绑定工具名的短时令牌。
        """
        if self.user_id is None:
            raise MCPError("MCPToolClient 缺少用户身份上下文", code="UNAUTHORIZED")
        claimed = arguments.get("actor")
        if claimed is not None and claimed != self.user_id:
            raise MCPError("工具入参 actor 与调用身份不一致", code="UNAUTHORIZED")
        try:
            actor_token = mint_user_token(
                self.user_id,
                tool=name,
                secret=self.user_token_secret,
                ttl_seconds=self.user_token_ttl_seconds,
            )
        except ValueError as exc:
            raise MCPError(str(exc), code="UNAUTHORIZED") from exc
        arguments = {**arguments, "actor": self.user_id, "actor_token": actor_token}

        last: Exception | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                session = await self._ensure_session()
                result = await session.call_tool(name, arguments)
            except Exception as exc:  # 连接/协议层问题：断开重连后重试
                last = exc
                await self._drop_session()
                logger.warning(
                    "mcp.transport_retry",
                    extra={"event": "tool", "tool": name, "status": attempt},
                )
                continue

            payload = _envelope(result)
            if not payload.get("ok"):
                error = payload.get("error") or {}
                raise MCPError(
                    str(error.get("message") or "工具调用失败"),
                    code=str(error.get("code") or "MCP_ERROR"),
                    details=error.get("details") or {},
                )
            data = payload.get("data")
            return data if isinstance(data, dict) else {}

        raise MCPError(f"MCP 服务不可用：{last}", code="MCP_UNAVAILABLE")
