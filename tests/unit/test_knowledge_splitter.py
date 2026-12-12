from __future__ import annotations

from pathlib import Path

from app.rag.loaders import load_documents
from app.rag.splitter import split_documents

KNOWLEDGE_DIR = Path(__file__).resolve().parents[2] / "knowledge"


def test_all_documents_are_loaded_with_category() -> None:
    documents = load_documents(KNOWLEDGE_DIR)

    assert len(documents) == 12
    assert {doc.category for doc in documents} == {
        "resource",
        "permission",
        "deploy",
        "security",
    }
    assert all(doc.doc_id and doc.title and doc.source for doc in documents)


def test_chunks_are_split_by_clause_and_unique() -> None:
    chunks = split_documents(load_documents(KNOWLEDGE_DIR))
    chunk_ids = [chunk.chunk_id for chunk in chunks]

    assert len(chunks) >= 45
    assert len(chunk_ids) == len(set(chunk_ids))


def test_known_clause_is_indexable() -> None:
    chunks = split_documents(load_documents(KNOWLEDGE_DIR))
    target = next(chunk for chunk in chunks if chunk.chunk_id == "RS-001#3.2")

    assert target.clause == "3.2"
    assert target.category == "resource"
    assert "16 核" in target.text
    assert "32G" in target.text


def test_brief_text_is_truncated_for_state() -> None:
    chunks = split_documents(load_documents(KNOWLEDGE_DIR))

    for chunk in chunks:
        assert len(chunk.brief()["text"]) <= 500
