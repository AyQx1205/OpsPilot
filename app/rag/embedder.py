"""向量化实现：确定性 Hash 版（测试/离线）与 OpenAI 兼容版。"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Sequence
from typing import Protocol

from langchain_openai import OpenAIEmbeddings

from app.core.config import EmbeddingMode, Settings
from app.rag.tokenizer import tokenize

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    dim: int
    # 向量空间标识：用于隔离集合名，避免 Hash/API 向量混写
    signature: str

    async def aembed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def aembed_query(self, text: str) -> list[float]: ...


class HashEmbedder:
    """把 token 哈希到固定维度并做 L2 归一化。

    不是语义向量，但相同词项会落到相同维度，足以验证检索通路与做离线评测；
    真实语义检索请切换 `EMBEDDING_MODE=openai`。
    """

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.signature = f"hash-{dim}"

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        tokens = tokenize(text)
        if not tokens:
            return vector
        for token in tokens:
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return vector
        return [value / norm for value in vector]

    async def aembed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    async def aembed_query(self, text: str) -> list[float]:
        return self._embed(text)


class OpenAIEmbedder:
    def __init__(self, settings: Settings) -> None:
        self._client = OpenAIEmbeddings(
            model=settings.embedding_model,
            openai_api_base=settings.openai_base_url,
            openai_api_key=settings.openai_api_key.get_secret_value() or "missing",
        )
        self.dim = settings.embedding_dim
        self.signature = f"openai-{settings.embedding_model}-{settings.embedding_dim}"

    async def aembed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._client.aembed_documents(list(texts))

    async def aembed_query(self, text: str) -> list[float]:
        return await self._client.aembed_query(text)


_COLLECTION_UNSAFE = re.compile(r"[^0-9a-zA-Z_]+")


def vector_collection_name(base: str, embedder: Embedder) -> str:
    """集合名绑定 embedder 标识，防止不同向量空间写入同一集合。"""
    suffix = _COLLECTION_UNSAFE.sub("_", embedder.signature).strip("_")
    return f"{base}_{suffix}" if suffix else base


def build_embedder(settings: Settings) -> Embedder:
    if settings.embedding_mode is EmbeddingMode.OPENAI:
        if not settings.openai_api_key.get_secret_value():
            logger.warning(
                "rag.embedding_key_missing_fallback_to_hash",
                extra={"event": "embedding", "error_code": "OPENAI_API_KEY_MISSING"},
            )
            return HashEmbedder(settings.embedding_dim)
        return OpenAIEmbedder(settings)
    return HashEmbedder(settings.embedding_dim)
