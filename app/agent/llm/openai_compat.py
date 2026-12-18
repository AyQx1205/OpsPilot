"""OpenAI 兼容端点的 LLM 实现（OpenAI / DeepSeek / 通义等兼容服务均可）。"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from app.agent.llm.base import LLMStructuredError
from app.core.config import Settings

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 2


class OpenAICompatClient:
    """通过 LangChain 的 `with_structured_output` 拿到强类型结果。"""

    def __init__(self, settings: Settings) -> None:
        self._model = ChatOpenAI(
            model=settings.openai_model,
            base_url=settings.openai_base_url,
            api_key=settings.openai_api_key.get_secret_value(),
            temperature=0.0,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        )

    async def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[Any],
        temperature: float = 0.0,
    ) -> Any:
        runnable = self._model.with_structured_output(schema, method="function_calling")
        messages: list[Any] = [SystemMessage(content=system), HumanMessage(content=user)]
        last_error: Exception | None = None

        for _attempt in range(MAX_ATTEMPTS):
            try:
                return await runnable.ainvoke(messages)
            except Exception as exc:  # 网络错误与解析错误统一按"本次失败"处理
                last_error = exc
                logger.warning(
                    "llm.structured_failed",
                    extra={"event": "llm", "error_code": type(exc).__name__},
                )
                messages.append(
                    HumanMessage(
                        content=f"上一次输出不合法（{type(exc).__name__}），请严格按 schema 重新输出。"
                    )
                )

        raise LLMStructuredError(
            f"结构化输出连续 {MAX_ATTEMPTS} 次失败：{type(last_error).__name__}"
        ) from last_error
