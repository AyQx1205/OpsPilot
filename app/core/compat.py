"""平台兼容处理。

Windows 默认的 ProactorEventLoop 不支持 `add_reader`，而 LangGraph 的
`AsyncPostgresSaver` 依赖 psycopg3 异步连接，必须运行在 SelectorEventLoop 上。

两层保障：
1. `configure_event_loop_policy()`：在 `import app` 时切换策略，覆盖脚本、
   pytest、Celery 这些"由我们的代码创建事件循环"的入口；
2. `run_with_compatible_loop()`：uvicorn 等框架可能用自己的 `loop_factory`
   建出 Proactor 循环（策略在循环创建之后才生效），此时把整段工作流放到
   一个独立的 Selector 循环里执行，避免运行时才报 psycopg InterfaceError。
"""

from __future__ import annotations

import asyncio
import selectors
import sys
from collections.abc import Awaitable, Callable
from typing import Any


def configure_event_loop_policy() -> None:
    """幂等地把 Windows 事件循环切到 Selector。

    由 `app/__init__.py` 在包导入时调用，早于任何事件循环创建。
    """
    if sys.platform != "win32":
        return
    policy_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
    if policy_cls is None:
        return
    if not isinstance(asyncio.get_event_loop_policy(), policy_cls):
        asyncio.set_event_loop_policy(policy_cls())


def selector_loop_required() -> bool:
    """当前运行循环是否与 psycopg 异步不兼容（仅 Windows Proactor 需要兜底）。"""
    if sys.platform != "win32":
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    return not isinstance(loop, asyncio.SelectorEventLoop)


async def run_with_compatible_loop(factory: Callable[[], Awaitable[Any]]) -> Any:
    """在工作流需要的循环上执行 `factory()`。

    正常情况下直接 await；仅当宿主框架建出了 Proactor 循环时，改到独立线程的
    Selector 循环中执行，保证 checkpointer 可用。
    """
    if not selector_loop_required():
        return await factory()

    def _run() -> Any:
        loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
        try:
            return loop.run_until_complete(factory())
        finally:
            loop.close()

    return await asyncio.to_thread(_run)
