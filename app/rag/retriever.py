"""混合检索入口：BM25 + Milvus → RRF → 规则加权 → top_k。

降级语义：向量库不可用时自动退化为纯 BM25，只记录告警，不阻断主流程。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from app.core.config import Settings
from app.rag.bm25_index import BM25Index
from app.rag.embedder import Embedder, build_embedder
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


class HybridRetriever:
    def __init__(
        self,
        *,
        index: BM25Index,
        embedder: Embedder,
        store: MilvusStore | None = None,
    ) -> None:
        self._index = index
        self._embedder = embedder
        self._store = store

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
        index_path = data_root / BM25_FILENAME

        if index_path.exists():
            index = BM25Index.load(index_path)
        elif knowledge_root.exists():
            index = BM25Index.build(split_documents(load_documents(knowledge_root)))
            index.save(index_path)
            logger.warning(
                "rag.index_rebuilt",
                extra={"event": "index_rebuilt", "status": len(index.chunks)},
            )
        else:
            logger.warning("rag.knowledge_missing", extra={"event": "index_missing"})
            index = BM25Index([], [])

        embedder = build_embedder(settings)
        store: MilvusStore | None = None
        try:
            candidate = MilvusStore(
                uri=settings.vector_db_uri,
                collection=settings.vector_db_collection,
                dim=embedder.dim,
            )
            if candidate.count() > 0:
                store = candidate
            else:
                candidate.close()
                logger.warning("rag.vector_index_empty", extra={"event": "vector_empty"})
        except Exception as exc:
            logger.warning(
                "rag.vector_store_unavailable",
                extra={"event": "vector_unavailable", "error_code": type(exc).__name__},
            )

        return cls(index=index, embedder=embedder, store=store)

    async def retrieve(
        self,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        category: str | None = None,
    ) -> list[RetrievedChunk]:
        if not query.strip() or not self._index.chunks:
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
