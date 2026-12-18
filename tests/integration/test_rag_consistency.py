"""RAG 索引一致性与降级可观测回归。

对应自检清单 #20（BM25 索引不校验）、#21（集合维度不复核）、
#22（Hash/API 向量空间混写）、#23（降级与无知识不可区分）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import AppEnv, EmbeddingMode, Settings
from app.rag.embedder import build_embedder, vector_collection_name
from app.rag.ingest import ingest_knowledge
from app.rag.milvus_store import MilvusStore
from app.rag.models import KnowledgeChunk
from app.rag.retriever import (
    BM25_MANIFEST_FILENAME,
    HybridRetriever,
    load_or_build_index,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE_DIR = ROOT / "knowledge"


def build_settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnv.TEST,
        "auth_mode": "dev_header",
        "database_url": (
            "postgresql+asyncpg://opspilot:Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
            "@127.0.0.1:15432/opspilot_test"
        ),
        "redis_url": "redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:16379/0",
        "vector_db_uri": str(tmp_path / "milvus.db"),
        "vector_db_collection": "kb_test",
        "embedding_dim": 64,
    }
    base.update(overrides)
    return Settings(**base)


def write_doc(
    root: Path,
    name: str,
    body: str,
    *,
    doc_id: str = "RS-001",
    title: str = "测试规范",
    heading: str = "1.1 配额上限",
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(
        f"---\ndoc_id: {doc_id}\ntitle: {title}\ncategory: resource\n---\n"
        f"# {title}\n\n## 1 资源申请\n\n### {heading}\n\n{body}\n",
        encoding="utf-8",
    )


def test_bm25_index_rebuilds_when_knowledge_changes(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    data = tmp_path / "data"
    write_doc(knowledge, "a.md", "第一版内容")
    first = load_or_build_index(knowledge_root=knowledge, data_root=data)
    assert first.chunks

    manifest = json.loads((data / BM25_MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["fingerprint"]
    assert manifest["chunks"] == len(first.chunks)

    write_doc(knowledge, "a.md", "第二版内容，长度与文本都发生变化，确保检测到索引过期")
    second = load_or_build_index(knowledge_root=knowledge, data_root=data)

    assert second.chunks
    assert second.chunks[0].text != first.chunks[0].text


def test_bm25_index_rebuilds_when_manifest_missing(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    data = tmp_path / "data"
    write_doc(knowledge, "a.md", "配额上限为 16 核")
    load_or_build_index(knowledge_root=knowledge, data_root=data)
    (data / BM25_MANIFEST_FILENAME).unlink()

    rebuilt = load_or_build_index(knowledge_root=knowledge, data_root=data)

    assert rebuilt.chunks
    assert (data / BM25_MANIFEST_FILENAME).exists()


def _chunk() -> KnowledgeChunk:
    return KnowledgeChunk(
        chunk_id="RS-001#1.1",
        doc_id="RS-001",
        title="测试规范",
        category="resource",
        clause="1.1",
        heading="1 资源申请 / 1.1 配额上限",
        text="配额上限为 16 核",
        source="a.md",
    )


def test_milvus_dimension_mismatch_is_rejected(tmp_path: Path) -> None:
    uri = str(tmp_path / "milvus.db")
    store = MilvusStore(uri=uri, collection="dim_check", dim=8)
    try:
        store.ensure_collection()
        store.upsert([_chunk()], [[0.1] * 8])
    finally:
        store.close()

    reopened = MilvusStore(uri=uri, collection="dim_check", dim=16)
    try:
        with pytest.raises(ValueError, match="维度"):
            reopened.ensure_collection()
        with pytest.raises(ValueError, match="维度"):
            reopened.count()
    finally:
        reopened.close()


def test_collection_name_is_scoped_by_embedder(tmp_path: Path) -> None:
    hash_settings = build_settings(tmp_path, embedding_mode=EmbeddingMode.HASH)
    openai_settings = build_settings(
        tmp_path,
        embedding_mode=EmbeddingMode.OPENAI,
        openai_api_key="sk-test",
    )

    hash_name = vector_collection_name("kb", build_embedder(hash_settings))
    openai_name = vector_collection_name("kb", build_embedder(openai_settings))

    assert hash_name == f"kb_hash_{hash_settings.embedding_dim}"
    assert openai_name != hash_name
    assert all(char.isalnum() or char == "_" for char in openai_name)

    # 缺 key 回退 Hash 时必须复用 Hash 集合，不能占用 API 向量空间
    fallback = build_embedder(build_settings(tmp_path, embedding_mode=EmbeddingMode.OPENAI))
    assert vector_collection_name("kb", fallback) == hash_name


async def test_ingest_and_retriever_share_scoped_collection(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    result = await ingest_knowledge(
        settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path
    )

    assert result.collection == f"kb_test_hash_{settings.embedding_dim}"
    retriever = HybridRetriever.from_settings(
        settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path
    )
    try:
        assert retriever.vector_enabled is True
        assert retriever.vector_count() == result.chunks
        assert retriever.retrieval_meta["vector_reason"] is None
    finally:
        retriever.close()


async def test_retriever_distinguishes_degraded_from_empty(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    data = tmp_path / "data"
    write_doc(knowledge, "a.md", "测试环境单项目配额上限为 16 核 CPU。")
    # BM25 在 N=2 且词只出现一次时 IDF 恰为 0，补两篇无关文档让命中分数为正
    write_doc(
        knowledge,
        "b.md",
        "生产环境部署必须提供回滚版本。",
        doc_id="DC-001",
        title="部署规范",
        heading="1.1 回滚要求",
    )
    write_doc(
        knowledge,
        "c.md",
        "审计日志需要留存至少 180 天。",
        doc_id="SO-002",
        title="审计规范",
        heading="1.1 留存要求",
    )
    settings = build_settings(tmp_path)

    retriever = HybridRetriever.from_settings(
        settings, knowledge_dir=knowledge, data_dir=data
    )
    try:
        assert retriever.chunk_count > 0
        assert retriever.vector_enabled is False
        meta = retriever.retrieval_meta
        assert meta["vector_reason"] == "collection_empty"
        assert meta["bm25_chunks"] > 0

        hits = await retriever.retrieve("配额上限", top_k=1)
        assert hits, "BM25 降级后仍应能检索到知识"
    finally:
        retriever.close()
