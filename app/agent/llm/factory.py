"""LLM 客户端工厂：按配置选择实现，并在真实模型不可用时降级到规则实现。"""

from __future__ import annotations

import logging
from typing import Any

from app.agent.llm.base import LLMClient, LLMError
from app.agent.llm.openai_compat import OpenAICompatClient
from app.agent.llm.rule_based import RuleBasedLLM
from app.core.config import LLMMode, Settings

logger = logging.getLogger(__name__)


class FallbackLLM:
    """先用真实模型；结构化输出失败或不可用时降级到规则实现。"""

    def __init__(self, primary: LLMClient, fallback: LLMClient) -> None:
        self._primary = primary
        self._fallback = fallback

    async def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[Any],
        temperature: float = 0.0,
    ) -> Any:
        try:
            return await self._primary.structured(
                system=system, user=user, schema=schema, temperature=temperature
            )
        except LLMError as exc:
            logger.warning(
                "llm.fallback_to_rule",
                extra={"event": "llm", "error_code": exc.code},
            )
            return await self._fallback.structured(
                system=system, user=user, schema=schema, temperature=temperature
            )


def build_llm_client(settings: Settings) -> LLMClient:
    if settings.llm_mode is LLMMode.RULE:
        return RuleBasedLLM()
    if not settings.openai_api_key.get_secret_value():
        logger.warning(
            "llm.api_key_missing_fallback_to_rule",
            extra={"event": "llm", "error_code": "OPENAI_API_KEY_MISSING"},
        )
        return RuleBasedLLM()
    return FallbackLLM(OpenAICompatClient(settings), RuleBasedLLM())
