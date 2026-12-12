"""Milvus 向量库访问层。

`MilvusClient` 是同步客户端，调用方需要放到线程里执行（见 retriever / ingest）。
Lite 模式传本地文件路径，standalone 模式传 http://host:19530，同一套代码。
"""

from __future__ import annotations

import logging
from pathlib import Path

from pymilvus import MilvusClient

from app.rag.models import KnowledgeChunk

logger = logging.getLogger(__name__)


class MilvusStore:
    def __init__(self, *, uri: str, collection: str, dim: int) -> None:
        self._collection = collection
        self._dim = dim
        self._loaded = False
        if not uri.startswith(("http://", "https://")):
            Path(uri).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._client = MilvusClient(uri=uri)

    @property
    def collection(self) -> str:
        return self._collection

    def ensure_collection(self) -> None:
        if not self._client.has_collection(self._collection):
            self._client.create_collection(
                collection_name=self._collection,
                dimension=self._dim,
                primary_field_name="id",
                id_type="string",
                vector_field_name="vector",
                metric_type="COSINE",
                auto_id=False,
            )
        self._ensure_loaded()

    def _ensure_loaded(self) -> None:
        """Milvus 集合默认是 released 状态，检索前必须 load。"""
        if self._loaded:
            return
        if self._client.has_collection(self._collection):
            self._client.load_collection(self._collection)
            self._loaded = True

    def upsert(self, chunks: list[KnowledgeChunk], vectors: list[list[float]]) -> int:
        if len(chunks) != len(vectors):
            raise ValueError("chunks 与 vectors 数量必须一致")
        if not chunks:
            return 0
        rows = [
            {
                "id": chunk.chunk_id,
                "vector": vector,
                "doc_id": chunk.doc_id,
                "title": chunk.title,
                "category": chunk.category,
                "clause": chunk.clause,
                "heading": chunk.heading,
                "text": chunk.text,
                "source": chunk.source,
            }
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        self._client.upsert(collection_name=self._collection, data=rows)
        return len(rows)

    def search(self, vector: list[float], *, top_k: int = 20) -> list[tuple[str, float]]:
        self._ensure_loaded()
        results = self._client.search(
            collection_name=self._collection,
            data=[vector],
            limit=top_k,
            output_fields=["clause"],
        )
        hits = results[0] if results else []
        return [(str(hit["id"]), float(hit.get("distance", 0.0))) for hit in hits]

    def count(self) -> int:
        if not self._client.has_collection(self._collection):
            return 0
        stats = self._client.get_collection_stats(self._collection)
        return int(stats.get("row_count", 0))

    def drop(self) -> None:
        if self._client.has_collection(self._collection):
            self._client.drop_collection(self._collection)

    def close(self) -> None:
        self._client.close()
