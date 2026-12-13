"""Milvus 向量库访问层。

`MilvusClient` 是同步客户端，调用方需要放到线程里执行（见 retriever / ingest）。
Lite 模式传本地文件路径，standalone 模式传 http://host:19530，同一套代码。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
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

    def _collection_dim(self) -> int | None:
        """读取已存在集合的向量维度；无法识别时返回 None。"""
        description = self._client.describe_collection(self._collection)
        for field in description.get("fields") or []:
            if field.get("name") != "vector":
                continue
            params = field.get("params") or {}
            dim = params.get("dim")
            return int(dim) if dim is not None else None
        return None

    def _verify_dimension(self) -> None:
        """集合已存在时复核维度，避免用错 embedder 直接检索/写入。"""
        if not self._client.has_collection(self._collection):
            return
        dim = self._collection_dim()
        if dim is None:
            logger.warning(
                "rag.vector_dim_unknown",
                extra={"event": "vector", "collection": self._collection},
            )
            return
        if dim != self._dim:
            raise ValueError(
                f"向量集合 {self._collection} 维度为 {dim}，"
                f"与当前 embedder 维度 {self._dim} 不一致，请重新 ingest 或更换集合名"
            )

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
        self._verify_dimension()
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
        self._verify_dimension()
        stats = self._client.get_collection_stats(self._collection)
        return int(stats.get("row_count", 0))

    def list_sources(self) -> set[str]:
        """返回集合中已有的来源文档，用于清理已删除/改名的文档。"""
        if not self._client.has_collection(self._collection):
            return set()
        rows = self._client.query(
            collection_name=self._collection,
            filter='source != ""',
            output_fields=["source"],
            limit=16384,
        )
        return {str(row["source"]) for row in rows if row.get("source")}

    def delete_by_sources(self, sources: Sequence[str]) -> int:
        """按来源删除整篇文档的向量，返回删除条数。"""
        targets = sorted({source for source in sources if source})
        if not targets or not self._client.has_collection(self._collection):
            return 0
        expression = f"source in {json.dumps(targets, ensure_ascii=False)}"
        result = self._client.delete(collection_name=self._collection, filter=expression)
        # Milvus 不同版本分别返回 dict / list[dict]，统一累加 delete_count
        if isinstance(result, dict):
            return int(result.get("delete_count", 0))
        if isinstance(result, list):
            return sum(
                int(item.get("delete_count", 0))
                for item in result
                if isinstance(item, dict)
            )
        return 0

    def flush(self) -> None:
        """删除/写入后立即刷盘，保证随后读取的统计与检索结果一致。"""
        if self._client.has_collection(self._collection):
            self._client.flush(self._collection)

    def drop(self) -> None:
        if self._client.has_collection(self._collection):
            self._client.drop_collection(self._collection)

    def close(self) -> None:
        self._client.close()
