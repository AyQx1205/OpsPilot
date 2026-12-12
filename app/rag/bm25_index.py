"""BM25 关键词索引。

持久化策略：把「切分结果 + 分词结果」写入 JSON，加载时用存储的 token 重建
BM25Okapi，避免每次启动重复分词，同时保持索引可读、可 diff。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from rank_bm25 import BM25Okapi

from app.rag.models import KnowledgeChunk
from app.rag.tokenizer import tokenize

logger = logging.getLogger(__name__)

INDEX_VERSION = 1


class BM25Index:
    def __init__(self, chunks: list[KnowledgeChunk], tokens: list[list[str]]) -> None:
        if len(chunks) != len(tokens):
            raise ValueError("chunks 与 tokens 数量必须一致")
        self.chunks = chunks
        self.tokens = tokens
        self._bm25 = BM25Okapi(tokens) if tokens else None

    @classmethod
    def build(cls, chunks: list[KnowledgeChunk]) -> BM25Index:
        return cls(list(chunks), [tokenize(f"{chunk.heading} {chunk.text}") for chunk in chunks])

    def search(self, query: str, *, top_k: int = 20) -> list[tuple[int, float]]:
        """返回 (chunk 下标, 分数)，按分数降序，过滤零分。"""
        if self._bm25 is None:
            return []
        query_tokens = tokenize(query)
        if not query_tokens:
            return []
        scores = self._bm25.get_scores(query_tokens)
        ranked = sorted(enumerate(scores), key=lambda item: item[1], reverse=True)
        return [(index, float(score)) for index, score in ranked[:top_k] if score > 0]

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": INDEX_VERSION,
            "chunks": [chunk.to_dict() for chunk in self.chunks],
            "tokens": self.tokens,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> BM25Index:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != INDEX_VERSION:
            raise ValueError(f"不支持的索引版本：{data.get('version')}")
        chunks = [KnowledgeChunk.from_dict(item) for item in data["chunks"]]
        return cls(chunks, data["tokens"])
