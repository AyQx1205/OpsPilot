"""Langfuse 接入（无 key 自动降级）。

设计要点：
1. **可选依赖**：未配置 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` 时返回空回调，
   Agent 主流程与测试完全不感知 Langfuse，也不需要网络；
2. **回调即埋点**：LangGraph 的节点执行为 chain run，LangChain 的 LLM/工具调用也会带上
   同一个 handler，因此一次任务在 Langfuse 里是一棵 trace → chain(节点) → generation 的树；
3. **元数据**：`task_id`/`user_id`/`project_id` 通过 `config["metadata"]` 注入 trace，
   便于按任务或用户过滤；
4. **主动 flush**：worker 进程是长驻的，任务结束显式 flush 才能及时上报（失败只告警）。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Observation:
    """一次图执行使用的观测句柄；未启用时是空实现。"""

    callbacks: list[Any] = field(default_factory=list)
    enabled: bool = False
    _flush: Callable[[], None] | None = None

    def flush(self) -> None:
        if self._flush is None:
            return
        try:
            self._flush()
        except Exception:  # 上报失败不影响业务结果
            logger.warning("langfuse.flush_failed", extra={"event": "trace"})


def _export_env(settings: Settings) -> None:
    """Langfuse SDK 通过环境变量读取密钥，这里把配置中心的同名项导出。"""
    os.environ.setdefault("LANGFUSE_PUBLIC_KEY", settings.langfuse_public_key)
    os.environ.setdefault(
        "LANGFUSE_SECRET_KEY", settings.langfuse_secret_key.get_secret_value()
    )
    os.environ.setdefault("LANGFUSE_HOST", settings.langfuse_host)


def build_observation(settings: Settings) -> Observation:
    if not settings.langfuse_enabled:
        return Observation()

    try:
        _export_env(settings)
        from langfuse import get_client
        from langfuse.langchain import CallbackHandler

        client = get_client()
        handler = CallbackHandler(update_trace=True)
        logger.info(
            "langfuse.enabled",
            extra={"event": "trace", "host": settings.langfuse_host},
        )
        return Observation(callbacks=[handler], enabled=True, _flush=client.flush)
    except Exception as exc:
        logger.warning(
            "langfuse.init_failed",
            extra={"event": "trace", "error_code": type(exc).__name__},
        )
        return Observation()


def trace_metadata(*, task_id: str, user_id: int, project_id: int | None) -> dict[str, Any]:
    """注入 trace 的标签与元数据（Langfuse 会按 metadata 建索引）。"""
    return {
        "task_id": task_id,
        "user_id": user_id,
        "project_id": project_id,
        "langfuse_tags": ["opspilot", f"task:{task_id[:8]}"],
        "langfuse_session_id": task_id,
    }
