"""审批超时处理（阶段六：脚本触发；阶段七改由 Celery beat 每 5 分钟执行）。

流程：
1. 把 `status='pending'` 且已过 `expires_at` 的审批单置为 `expired`，同步把申请单置为 `expired`；
2. 写 `audit_logs(action='approval.expired')`；
3. 可选地用 `{"decision": "timeout"}` 恢复对应工作流，让任务正常收尾为 failed。

用法：
    python scripts/expire_approvals.py            # 只过期，不恢复工作流
    python scripts/expire_approvals.py --resume   # 过期并恢复工作流
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.runner import resume_with_approval  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.db.session import Database  # noqa: E402
from app.services import workflow_service as wf  # noqa: E402


async def expire_approvals(settings: Settings, *, resume: bool) -> list[dict[str, object]]:
    database = Database(settings)
    try:
        async with database.session() as session:
            expired = await wf.expire_approvals(session, now=wf.business_now(settings))
        print(f"expired approvals: {len(expired)}")
        for item in expired:
            print(
                f"  approval={item['approval_id']} request={item['request_id']} task={item['task_id']}"
            )
        if not resume:
            return expired
        for item in expired:
            task_id = str(item["task_id"])
            try:
                await resume_with_approval(
                    task_id, "timeout", approver_id=0, comment="审批超时", settings=settings
                )
                print(f"  resumed task {task_id} -> timeout")
            except Exception as exc:  # 恢复失败不影响过期结果，人工可重试
                print(f"  resume task {task_id} failed: {exc}")
        return expired
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="把超时的待审批单据置为 expired")
    parser.add_argument("--resume", action="store_true", help="过期后恢复工作流（decision=timeout）")
    args = parser.parse_args()
    settings = get_settings()
    asyncio.run(expire_approvals(settings, resume=args.resume))


if __name__ == "__main__":
    main()
