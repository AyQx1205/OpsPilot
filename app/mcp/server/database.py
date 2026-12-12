"""MCP 服务端数据库会话提供者。

MCP Server 是独立进程，按环境变量自建连接池；测试通过 `use_session_factory`
注入测试库会话工厂，避免在一个测试进程里再起一套连接配置。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.db.session import Database

_session_factory: async_sessionmaker[AsyncSession] | None = None
_owner: Database | None = None
_lock = asyncio.Lock()


def use_session_factory(factory: async_sessionmaker[AsyncSession]) -> None:
    """测试注入：直接使用给定会话工厂。"""
    global _session_factory
    _session_factory = factory


def current_session_factory() -> async_sessionmaker[AsyncSession] | None:
    return _session_factory


def clear_session_factory() -> None:
    """测试清理：取消注入，下次调用会回到按环境变量自建连接池。"""
    global _session_factory
    _session_factory = None


async def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """惰性创建服务端自己的连接池。"""
    global _session_factory, _owner
    if _session_factory is not None:
        return _session_factory
    async with _lock:
        if _session_factory is None:
            database = Database(get_settings())
            _owner = database
            _session_factory = database.session_factory
    return _session_factory


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """一次工具调用一个事务：正常提交，异常回滚。"""
    factory = await get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def shutdown() -> None:
    """关闭自建连接池（测试清理用）。"""
    global _session_factory, _owner
    _session_factory = None
    if _owner is not None:
        await _owner.dispose()
        _owner = None
