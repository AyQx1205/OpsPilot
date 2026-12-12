"""重建知识库：切分 → BM25 落盘 → 写入 Milvus。

用法：
    python scripts/ingest_kb.py               # BM25 + 向量
    python scripts/ingest_kb.py --no-vectors  # 只建 BM25
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.rag.ingest import ingest_knowledge  # noqa: E402


async def main(with_vectors: bool) -> None:
    settings = get_settings()
    result = await ingest_knowledge(settings, with_vectors=with_vectors)
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="重建 OpsPilot 知识库索引")
    parser.add_argument("--no-vectors", action="store_true", help="跳过向量写入")
    args = parser.parse_args()
    asyncio.run(main(not args.no_vectors))
