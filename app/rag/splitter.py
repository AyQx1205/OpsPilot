"""按标题层级与条款编号切分文档。

切分规则：
- `##` 判断章节，`###` 判断条款；
- 有 `###` 时以条款为最小切分单元，没有 `###` 时以章节为单元；
- 条款号从标题开头的数字提取（如 "3.2 测试环境配额上限" → "3.2"），用作可引用的 clause。
"""

from __future__ import annotations

import re

from app.rag.models import KnowledgeChunk, KnowledgeDoc

_CLAUSE_PREFIX = re.compile(r"^(\d+(?:\.\d+)*)")
_SLUG_CLEANER = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def _clause_of(heading: str) -> str:
    match = _CLAUSE_PREFIX.match(heading.strip())
    return match.group(1) if match else ""


def _slug(text: str) -> str:
    cleaned = _SLUG_CLEANER.sub("-", text.lower()).strip("-")
    return cleaned[:24] or "section"


def split_document(doc: KnowledgeDoc) -> list[KnowledgeChunk]:
    chunks: list[KnowledgeChunk] = []
    section_title: str | None = None
    section_body: list[str] = []
    clause_title: str | None = None
    clause_body: list[str] = []

    def emit(title: str, body: list[str], parent: str | None) -> None:
        text = "\n".join(body).strip()
        if not text:
            return
        clause = _clause_of(title)
        chunks.append(
            KnowledgeChunk(
                chunk_id=f"{doc.doc_id}#{clause or _slug(title)}",
                doc_id=doc.doc_id,
                title=doc.title,
                category=doc.category,
                clause=clause,
                heading=f"{parent} / {title}" if parent else title,
                text=text,
                source=doc.source,
            )
        )

    def flush_clause() -> None:
        nonlocal clause_title, clause_body
        if clause_title is not None:
            emit(clause_title, clause_body, section_title)
        clause_title = None
        clause_body = []

    def flush_section() -> None:
        nonlocal section_title, section_body
        flush_clause()
        if section_title is not None and section_body:
            emit(section_title, section_body, None)
        section_title = None
        section_body = []

    for raw in doc.body.splitlines():
        line = raw.rstrip()
        if line.startswith("# "):
            continue
        if line.startswith("### "):
            flush_clause()
            clause_title = line[4:].strip()
            continue
        if line.startswith("## "):
            flush_section()
            section_title = line[3:].strip()
            continue
        if clause_title is not None:
            clause_body.append(line)
        else:
            section_body.append(line)

    flush_section()
    return chunks


def split_documents(docs: list[KnowledgeDoc]) -> list[KnowledgeChunk]:
    chunks: list[KnowledgeChunk] = []
    for doc in docs:
        chunks.extend(split_document(doc))
    return chunks
