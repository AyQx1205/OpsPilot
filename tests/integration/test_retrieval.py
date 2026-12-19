"""检索链路集成测试：真实 Milvus Lite + BM25 + RRF。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import AppEnv, Settings
from app.rag.ingest import ingest_knowledge
from app.rag.retriever import HybridRetriever

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE_DIR = ROOT / "knowledge"
QUERIES: list[dict[str, object]] = json.loads(
    (ROOT / "evals" / "retrieval_queries.json").read_text(encoding="utf-8")
)


def build_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        auth_mode="dev_header",
        database_url=(
            "postgresql+asyncpg://opspilot:Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
            "@127.0.0.1:15432/opspilot_test"
        ),
        redis_url="redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:16379/0",
        vector_db_uri=str(tmp_path / "milvus.db"),
        vector_db_collection="kb_test",
        embedding_dim=128,
    )


async def test_ingest_is_idempotent_and_hybrid_retrieval_works(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    first = await ingest_knowledge(settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path)
    assert first.documents == 12
    assert first.chunks >= 45
    assert first.vectors == first.chunks

    second = await ingest_knowledge(settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path)
    assert second.chunks == first.chunks
    assert second.vectors == first.vectors

    retriever = HybridRetriever.from_settings(
        settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path
    )
    try:
        assert retriever.vector_enabled is True
        assert retriever.vector_count() == first.chunks

        hits = await retriever.retrieve("测试环境单项目配额上限是多少", top_k=3)
        assert hits, "检索结果为空"
        assert hits[0].chunk.chunk_id == "RS-001#3.2"
        assert hits[0].bm25_rank is not None
        assert hits[0].vector_rank is not None
    finally:
        retriever.close()


async def test_eval_hit_rate_meets_threshold(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    await ingest_knowledge(settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path)
    retriever = HybridRetriever.from_settings(
        settings, knowledge_dir=KNOWLEDGE_DIR, data_dir=tmp_path
    )
    hits = 0
    try:
        for item in QUERIES:
            results = await retriever.retrieve(str(item["query"]), top_k=3)
            found = {result.chunk.chunk_id for result in results}
            if found & set(item["expected"]):  # type: ignore[arg-type]
                hits += 1
    finally:
        retriever.close()

    hit_rate = hits / len(QUERIES)
    assert hit_rate >= 0.8, f"hit@3={hit_rate:.3f}"
