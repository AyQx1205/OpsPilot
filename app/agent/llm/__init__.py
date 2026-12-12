"""LLM 适配层。"""

from __future__ import annotations

from app.agent.llm.base import LLMClient, LLMError, LLMStructuredError
from app.agent.llm.extraction import ExtractedRequest, IntentExtraction
from app.agent.llm.factory import FallbackLLM, build_llm_client
from app.agent.llm.rule_based import RuleBasedLLM

__all__ = [
    "ExtractedRequest",
    "FallbackLLM",
    "IntentExtraction",
    "LLMClient",
    "LLMError",
    "LLMStructuredError",
    "RuleBasedLLM",
    "build_llm_client",
]
