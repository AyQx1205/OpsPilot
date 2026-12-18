"""知识重建一致性回归：删除文档/条款后旧 chunk 不得残留（#25）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import AppEnv, Settings
from app.rag.ingest import ingest_knowledge
from app.rag.retriever import HybridRetriever

pytestmark = pytest.mark.integration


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
        vector_db_collection="kb_sync",
        embedding_dim=64,
    )


def write_doc(
    root: Path,
    name: str,
    *,
    doc_id: str,
    title: str,
    clauses: dict[str, str],
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    body = "\n\n".join(f"### {heading}\n\n{text}" for heading, text in clauses.items())
    (root / name).write_text(
        f"---\ndoc_id: {doc_id}\ntitle: {title}\ncategory: resource\n---\n"
        f"# {title}\n\n## 1 规范\n\n{body}\n",
        encoding="utf-8",
    )


async def test_reingest_removes_stale_documents_and_clauses(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    data = tmp_path / "data"
    write_doc(
        knowledge,
        "a.md",
        doc_id="RS-001",
        title="资源规范",
        clauses={
            "1.1 配额上限": "测试环境配额上限为 16 核。",
            "1.2 退役条件": "资源闲置 30 天后可以退役。",
        },
    )
    write_doc(
        knowledge,
        "b.md",
        doc_id="DC-001",
        title="部署规范",
        clauses={"1.1 回滚要求": "生产部署必须提供回滚版本。"},
    )
    settings = build_settings(tmp_path)

    first = await ingest_knowledge(settings, knowledge_dir=knowledge, data_dir=data)
    assert first.vectors == 3

    # 删除整篇 b.md，并移除 a.md 的 1.2 条款
    (knowledge / "b.md").unlink()
    write_doc(
        knowledge,
        "a.md",
        doc_id="RS-001",
        title="资源规范",
        clauses={"1.1 配额上限": "测试环境配额上限为 16 核。"},
    )
    second = await ingest_knowledge(settings, knowledge_dir=knowledge, data_dir=data)

    assert second.vectors == 1
    retriever = HybridRetriever.from_settings(
        settings, knowledge_dir=knowledge, data_dir=data
    )
    try:
        assert retriever.vector_count() == 1
        assert retriever.retrieval_meta["vector_reason"] is None

        removed_doc = await retriever.retrieve("回滚版本", top_k=3)
        assert all(hit.chunk.source != "b.md" for hit in removed_doc)

        removed_clause = await retriever.retrieve("退役 闲置 30 天", top_k=3)
        assert all(hit.chunk.chunk_id != "RS-001#1.2" for hit in removed_clause)
    finally:
        retriever.close()
