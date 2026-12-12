"""混合检索融合策略。

RRF（Reciprocal Rank Fusion）负责合并两路排名，规则加权负责把
「条款号精确命中」「标题命中」「类目匹配」这类确定性信号放大。
不用 LLM 重排：结果必须可复现、可单测。
"""

from __future__ import annotations

from collections.abc import Sequence

from app.rag.models import KnowledgeChunk

RRF_K = 60
HEADING_BONUS = 0.3
CLAUSE_BONUS = 1.0
CATEGORY_BONUS = 0.2


def reciprocal_rank_fusion(
    bm25_ids: Sequence[str], vector_ids: Sequence[str], *, k: int = RRF_K
) -> dict[str, float]:
    """score = Σ 1/(k + rank)，rank 从 1 开始。"""
    scores: dict[str, float] = {}
    for rank, chunk_id in enumerate(bm25_ids, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    for rank, chunk_id in enumerate(vector_ids, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return scores


def rule_multiplier(
    chunk: KnowledgeChunk,
    *,
    tokens: set[str],
    clauses: set[str],
    category: str | None = None,
) -> float:
    """按确定性信号放大分数；返回一个 >= 1 的乘数。"""
    multiplier = 1.0
    if tokens and any(token in chunk.heading.lower() for token in tokens):
        multiplier += HEADING_BONUS
    if chunk.clause and chunk.clause in clauses:
        multiplier += CLAUSE_BONUS
    if category is not None and chunk.category == category:
        multiplier += CATEGORY_BONUS
    return multiplier
