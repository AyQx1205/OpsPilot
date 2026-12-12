"""知识库数据结构。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

# 写入图状态的正文上限，避免 checkpoint 膨胀
MAX_STATE_TEXT = 500


@dataclass(frozen=True, slots=True)
class KnowledgeDoc:
    doc_id: str
    title: str
    category: str
    source: str
    body: str


@dataclass(frozen=True, slots=True)
class KnowledgeChunk:
    chunk_id: str
    doc_id: str
    title: str
    category: str
    clause: str
    heading: str
    text: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KnowledgeChunk:
        return cls(
            chunk_id=data["chunk_id"],
            doc_id=data["doc_id"],
            title=data["title"],
            category=data["category"],
            clause=data["clause"],
            heading=data["heading"],
            text=data["text"],
            source=data["source"],
        )

    def brief(self) -> dict[str, Any]:
        """注入图状态的精简视图：正文截断，保留可引用的条款标识。"""
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "title": self.title,
            "category": self.category,
            "clause": self.clause,
            "heading": self.heading,
            "text": self.text[:MAX_STATE_TEXT],
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk: KnowledgeChunk
    bm25_rank: int | None
    vector_rank: int | None
    bm25_score: float
    vector_score: float
    final_score: float

    def brief(self) -> dict[str, Any]:
        payload = self.chunk.brief()
        payload["scores"] = {
            "bm25": round(self.bm25_score, 4),
            "vector": round(self.vector_score, 4),
            "final": round(self.final_score, 5),
        }
        payload["ranks"] = {"bm25": self.bm25_rank, "vector": self.vector_rank}
        return payload
