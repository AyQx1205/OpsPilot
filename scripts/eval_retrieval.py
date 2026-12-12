"""检索效果评测：hit@3 与 MRR。

用法：python scripts/eval_retrieval.py
退出码 1 表示 hit@3 低于阈值（默认 0.8）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.rag.retriever import HybridRetriever  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QUERIES_PATH = ROOT / "evals" / "retrieval_queries.json"
TOP_K = 3
THRESHOLD = 0.8


async def evaluate() -> int:
    settings = get_settings()
    retriever = HybridRetriever.from_settings(settings)
    queries: list[dict[str, object]] = json.loads(QUERIES_PATH.read_text(encoding="utf-8"))
    hits = 0
    reciprocal = 0.0
    print(f"vector_enabled={retriever.vector_enabled} chunks={retriever.chunk_count}")
    try:
        for index, item in enumerate(queries, start=1):
            query = str(item["query"])
            expected = set(item["expected"])  # type: ignore[arg-type]
            results = await retriever.retrieve(query, top_k=TOP_K)
            ids = [result.chunk.chunk_id for result in results]
            rank = next(
                (position for position, chunk_id in enumerate(ids, start=1) if chunk_id in expected),
                None,
            )
            if rank is not None:
                hits += 1
                reciprocal += 1.0 / rank
            mark = "Y" if rank else "N"
            print(f"{index:>2} {mark} rank={rank or '-':<4} {query} -> {ids}")
    finally:
        retriever.close()

    total = len(queries)
    hit_at_k = hits / total if total else 0.0
    mrr = reciprocal / total if total else 0.0
    print(f"\nqueries={total} hit@{TOP_K}={hit_at_k:.3f} mrr={mrr:.3f} threshold={THRESHOLD}")
    return 0 if hit_at_k >= THRESHOLD else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(evaluate()))
