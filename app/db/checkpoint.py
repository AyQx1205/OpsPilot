"""LangGraph 检查点（状态持久化）。

`AsyncPostgresSaver` 基于 psycopg3 异步连接，与业务层的 asyncpg 并存：
- 业务数据：SQLAlchemy + asyncpg
- 图状态：LangGraph checkpointer + psycopg

Windows 上 psycopg 异步要求 SelectorEventLoop，见 app/core/compat.py。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.core.config import Settings, render_database_uri


def psycopg_dsn(database_url: str) -> str:
    """把 SQLAlchemy 的 asyncpg URL 转成 psycopg 可用的 DSN。

    通过解析后重新 percent-encode 保证空格、`+`、`@` 等字符都不会破坏 URI；
    libpq 会按 URI 规则解码回原始密码。
    """
    if not database_url.startswith("postgresql+asyncpg://"):
        raise ValueError("需要 postgresql+asyncpg:// 形式的 SQLAlchemy URL")
    return render_database_uri(database_url, drivername="postgresql")


@asynccontextmanager
async def postgres_checkpointer(settings: Settings) -> AsyncIterator[AsyncPostgresSaver]:
    """每个任务一个 checkpointer 生命周期，避免跨事件循环复用连接。"""
    async with AsyncPostgresSaver.from_conn_string(
        settings.psycopg_database_url
    ) as saver:
        await saver.setup()
        yield saver
