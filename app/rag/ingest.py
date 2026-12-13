"""知识库构建（ingest）。

流程：加载 Markdown → 切分 → 建 BM25 索引并落盘 → 向量化 → 写入 Milvus。
幂等性：chunk_id 由「doc_id#clause」确定，写入走 upsert，重复执行数量不变。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

from app.core.config import Settings
from app.rag.bm25_index import BM25Index
from app.rag.embedder import build_embedder, vector_collection_name
from app.rag.loaders import load_documents
from app.rag.milvus_store import MilvusStore
from app.rag.retriever import PROJECT_ROOT, save_bm25_index
from app.rag.splitter import split_documents

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IngestResult:
    documents: int
    chunks: int
    vectors: int
    collection: str | None
    bm25_path: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


async def ingest_knowledge(
    settings: Settings,
    *,
    knowledge_dir: Path | None = None,
    data_dir: Path | None = None,
    with_vectors: bool = True,
) -> IngestResult:
    knowledge_root = knowledge_dir or PROJECT_ROOT / "knowledge"
    data_root = data_dir or PROJECT_ROOT / "data"

    documents = load_documents(knowledge_root)
    chunks = split_documents(documents)
    if not chunks:
        raise ValueError(f"知识库为空：{knowledge_root}")

    index = BM25Index.build(chunks)
    bm25_path = save_bm25_index(index, knowledge_root=knowledge_root, data_root=data_root)

    vectors = 0
    collection: str | None = None
    if with_vectors:
        embedder = build_embedder(settings)
        store = MilvusStore(
            uri=settings.vector_db_uri,
            collection=vector_collection_name(settings.vector_db_collection, embedder),
            dim=embedder.dim,
        )
        try:
            embeddings = await embedder.aembed_documents(
                [f"{chunk.heading}\n{chunk.text}" for chunk in chunks]
            )
            await asyncio.to_thread(store.ensure_collection)
            current_sources = {chunk.source for chunk in chunks}
            existing_sources = await asyncio.to_thread(store.list_sources)
            # 先删除当前文档的旧 chunk（条款可能被删改）与已删除文档的残留，再整体写入
            stale_sources = existing_sources - current_sources
            await asyncio.to_thread(
                store.delete_by_sources, sorted(current_sources | stale_sources)
            )
            vectors = await asyncio.to_thread(store.upsert, chunks, embeddings)
            await asyncio.to_thread(store.flush)
            collection = store.collection
        finally:
            store.close()

    logger.info(
        "rag.ingest_done",
        extra={"event": "ingest", "status": len(chunks)},
    )
    return IngestResult(
        documents=len(documents),
        chunks=len(chunks),
        vectors=vectors,
        collection=collection,
        bm25_path=str(bm25_path),
    )
