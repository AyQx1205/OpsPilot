"""种子数据 CLI：不启动 HTTP 服务也能初始化模拟系统数据。

用法：
    python scripts/seed_demo.py

与 `POST /api/v1/admin/seed` 共用同一套幂等逻辑；重复执行只会返回全 0。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# 允许在未安装为包时直接以脚本方式运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.db.session import Database  # noqa: E402
from app.services.seed_service import seed_all  # noqa: E402


async def main() -> None:
    settings = get_settings()
    database = Database(settings)
    try:
        async with database.session() as session:
            result = await seed_all(session)
    finally:
        await database.dispose()
    print("seed created:", result.as_dict())


if __name__ == "__main__":
    asyncio.run(main())
