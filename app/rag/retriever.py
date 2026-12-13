"""混合检索入口：BM25 + Milvus → RRF → 规则加权 → top_k。

降级语义：向量库不可用时自动退化为纯 BM25，只记录告警，不阻断主流程。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from app.core.config import EmbeddingMode, Settings
from app.rag.bm25_index import INDEX_VERSION, BM25Index
from app.rag.embedder import Embedder, HashEmbedder, build_embedder, vector_collection_name
from app.rag.hybrid import reciprocal_rank_fusion, rule_multiplier
from app.rag.loaders import load_documents
from app.rag.milvus_store import MilvusStore
from app.rag.models import RetrievedChunk
from app.rag.splitter import split_documents
from app.rag.tokenizer import clause_numbers, query_tokens

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TOP_K = 5
DEFAULT_CANDIDATES = 20
BM25_FILENAME = "bm25_index.json"
BM25_MANIFEST_FILENAME = "bm25_index.meta.json"
BM25_MANIFEST_VERSION = 1


def _knowledge_fingerprint(knowledge_root: Path) -> str:
    """知识库内容指纹：按相对路径 + 内容哈希，用于判断索引是否过期。"""
    digest = hashlib.sha256()
    if not knowledge_root.exists():
        return digest.hexdigest()
    for path in sorted(knowledge_root.rglob("*.md")):
        digest.update(path.relative_to(knowledge_root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def save_bm25_index(index: BM25Index, *, knowledge_root: Path, data_root: Path) -> Path:
    """保存 BM25 索引与 manifest（内容指纹/条数），供下次启动校验。"""
    index_path = data_root / BM25_FILENAME
    index.save(index_path)
    manifest = {
        "version": BM25_MANIFEST_VERSION,
        "index_version": INDEX_VERSION,
        "fingerprint": _knowledge_fingerprint(knowledge_root),
        "chunks": len(index.chunks),
    }
    (data_root / BM25_MANIFEST_FILENAME).write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return index_path


def load_or_build_index(*, knowledge_root: Path, data_root: Path) -> BM25Index:
    """加载索引前校验 manifest；过期/缺失/损坏一律重建，避免读旧知识。"""
    index_path = data_root / BM25_FILENAME
    manifest_path = data_root / BM25_MANIFEST_FILENAME
    fingerprint = _knowledge_fingerprint(knowledge_root)

    if index_path.exists() and manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "rag.index_manifest_invalid",
                extra={"event": "index_manifest", "error_code": type(exc).__name__},
            )
        else:
            if (
                manifest.get("version") == BM25_MANIFEST_VERSION
                and manifest.get("index_version") == INDEX_VERSION
                and manifest.get("fingerprint") == fingerprint
            ):
                try:
                    return BM25Index.load(index_path)
                except (OSError, ValueError, KeyError) as exc:
                    logger.warning(
                        "rag.index_load_failed",
                        extra={"event": "index_load", "error_code": type(exc).__name__},
                    )
            else:
                logger.warning(
                    "rag.index_stale",
                    extra={"event": "index_stale", "status": manifest.get("chunks")},
                )

    if knowledge_root.exists():
        index = BM25Index.build(split_documents(load_documents(knowledge_root)))
        save_bm25_index(index, knowledge_root=knowledge_root, data_root=data_root)
        logger.warning(
            "rag.index_rebuilt",
            extra={"event": "index_rebuilt", "status": len(index.chunks)},
        )
        return index

    logger.warning("rag.knowledge_missing", extra={"event": "index_missing"})
    return BM25Index([], [])


class HybridRetriever:
    def __init__(
        self,
        *,
        index: BM25Index,
        embedder: Embedder,
        store: MilvusStore | None = None,
        vector_reason: str | None = None,
        vector_error: str | None = None,
        embedding_fallback: bool = False,
    ) -> None:
        self._index = index
        self._embedder = embedder
        self._store = store
        self._vector_reason = vector_reason
        self._vector_error = vector_error
        self._embedding_fallback = embedding_fallback

    @property
    def chunk_count(self) -> int:
        return len(self._index.chunks)

    @property
    def vector_enabled(self) -> bool:
        return self._store is not None

    def vector_count(self) -> int:
        if self._store is None:
            return 0
        return self._store.count()

    @property
    def retrieval_meta(self) -> dict[str, Any]:
        """检索栈可观测信息：区分"无知识"与"向量降级"。"""
        return {
            "bm25_chunks": self.chunk_count,
            "vector_enabled": self.vector_enabled,
            "vector_reason": self._vector_reason,
            "vector_error": self._vector_error,
            "vector_count": self.vector_count() if self.vector_enabled else 0,
            "embedding_fallback": self._embedding_fallback,
        }

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        knowledge_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> HybridRetriever:
        knowledge_root = knowledge_dir or PROJECT_ROOT / "knowledge"
        data_root = data_dir or PROJECT_ROOT / "data"
        index = load_or_build_index(knowledge_root=knowledge_root, data_root=data_root)

        embedder = build_embedder(settings)
        embedding_fallback = (
            settings.embedding_mode is EmbeddingMode.OPENAI
            and isinstance(embedder, HashEmbedder)
        )
        collection = vector_collection_name(settings.vector_db_collection, embedder)
        store: MilvusStore | None = None
        vector_reason: str | None = None
        vector_error: str | None = None
        try:
            candidate = MilvusStore(
                uri=settings.vector_db_uri,
                collection=collection,
                dim=embedder.dim,
            )
            if candidate.count() > 0:
                store = candidate
            else:
                candidate.close()
                vector_reason = "collection_empty"
                logger.warning(
                    "rag.vector_index_empty",
                    extra={"event": "vector_empty", "collection": collection},
                )
        except Exception as exc:
            vector_reason = "store_unavailable"
            vector_error = type(exc).__name__
            logger.warning(
                "rag.vector_store_unavailable",
                extra={
                    "event": "vector_unavailable",
                    "error_code": vector_error,
                    "collection": collection,
                },
            )

        return cls(
            index=index,
            embedder=embedder,
            store=store,
            vector_reason=vector_reason,
            vector_error=vector_error,
            embedding_fallback=embedding_fallback,
        )

    async def retrieve(
        self,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        category: str | None = None,
    ) -> list[RetrievedChunk]:
        if not query.strip():
            return []
        if not self._index.chunks:
            # 与"向量库降级"区分：这是知识库本身为空
            logger.info(
                "rag.retrieve_empty",
                extra={
                    "event": "retrieve",
                    "reason": "no_knowledge",
                    "vector_reason": self._vector_reason,
                },
            )
            return []

        candidates = max(top_k, DEFAULT_CANDIDATES)
        bm25_rows = self._index.search(query, top_k=candidates)
        bm25_hits: list[tuple[str, float]] = [
            (self._index.chunks[position].chunk_id, score) for position, score in bm25_rows
        ]
        bm25_scores = dict(bm25_hits)

        vector_hits: list[tuple[str, float]] = []
        if self._store is not None:
            try:
                vector = await self._embedder.aembed_query(query)
                vector_hits = await asyncio.to_thread(self._store.search, vector, top_k=candidates)
            except Exception as exc:
                logger.warning(
                    "rag.vector_search_failed",
                    extra={"event": "vector_search_failed", "error_code": type(exc).__name__},
                )

        fused = reciprocal_rank_fusion(
            [chunk_id for chunk_id, _ in bm25_hits],
            [chunk_id for chunk_id, _ in vector_hits],
        )
        if not fused:
            logger.info(
                "rag.retrieve_empty",
                extra={
                    "event": "retrieve",
                    "reason": "no_match",
                    "vector_enabled": self.vector_enabled,
                    "vector_reason": self._vector_reason,
                },
            )
            return []

        chunks_by_id = {chunk.chunk_id: chunk for chunk in self._index.chunks}
        bm25_rank = {chunk_id: rank for rank, (chunk_id, _) in enumerate(bm25_hits, start=1)}
        vector_rank = {chunk_id: rank for rank, (chunk_id, _) in enumerate(vector_hits, start=1)}
        vector_scores = dict(vector_hits)
        tokens = query_tokens(query)
        clauses = clause_numbers(query)

        results: list[RetrievedChunk] = []
        for chunk_id, base_score in fused.items():
            chunk = chunks_by_id.get(chunk_id)
            if chunk is None:
                continue
            if category is not None and chunk.category != category:
                continue
            final_score = base_score * rule_multiplier(
                chunk, tokens=tokens, clauses=clauses, category=category
            )
            results.append(
                RetrievedChunk(
                    chunk=chunk,
                    bm25_rank=bm25_rank.get(chunk_id),
                    vector_rank=vector_rank.get(chunk_id),
                    bm25_score=bm25_scores.get(chunk_id, 0.0),
                    vector_score=vector_scores.get(chunk_id, 0.0),
                    final_score=final_score,
                )
            )

        results.sort(key=lambda item: item.final_score, reverse=True)
        return results[:top_k]

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
