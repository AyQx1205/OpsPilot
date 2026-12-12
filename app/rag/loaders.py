"""Markdown 知识文档加载。

文档头部使用极简 front matter（`---` 包裹的 key: value），解析不需要额外依赖。
字段：doc_id / title / category / version。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from app.rag.models import KnowledgeDoc

logger = logging.getLogger(__name__)

FRONT_MATTER_MARKER = "---"
_HEADING_PATTERN = re.compile(r"^#\s+(.+)$", re.MULTILINE)


def parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    """返回 (元数据, 正文)。没有 front matter 时元数据为空、正文原样返回。"""
    if not text.startswith(FRONT_MATTER_MARKER):
        return {}, text
    parts = text.split(FRONT_MATTER_MARKER, 2)
    if len(parts) < 3:
        return {}, text
    meta: dict[str, str] = {}
    for line in parts[1].strip().splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    return meta, parts[2].lstrip("\n")


def _first_heading(body: str) -> str | None:
    match = _HEADING_PATTERN.search(body)
    return match.group(1).strip() if match else None


def load_documents(root: Path) -> list[KnowledgeDoc]:
    """递归加载目录下全部 Markdown，按路径排序保证结果稳定。"""
    documents: list[KnowledgeDoc] = []
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        meta, body = parse_front_matter(text)
        documents.append(
            KnowledgeDoc(
                doc_id=meta.get("doc_id") or path.stem.upper(),
                title=meta.get("title") or _first_heading(body) or path.stem,
                category=meta.get("category") or path.parent.name,
                source=path.relative_to(root).as_posix(),
                body=body,
            )
        )
    logger.info("rag.documents_loaded", extra={"event": "load", "status": len(documents)})
    return documents
