"""LLM 客户端抽象与错误定义。

刻意只暴露 `structured`：结构化输出是 Agent 唯一的模型依赖点。
自然语言答案由 finalize 节点用确定性模板拼装，便于审计与测试复现。
"""

from __future__ import annotations

from typing import Protocol, TypeVar

from pydantic import BaseModel

from app.core.errors import AppError

ModelT = TypeVar("ModelT", bound=BaseModel)


class LLMError(AppError):
    default_code = "LLM_ERROR"
    default_status = 502


class LLMStructuredError(LLMError):
    default_code = "LLM_STRUCTURED_OUTPUT_INVALID"


class LLMClient(Protocol):
    async def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[ModelT],
        temperature: float = 0.0,
    ) -> ModelT:
        """按给定 schema 返回结构化结果；失败时抛 LLMStructuredError。"""
        ...
