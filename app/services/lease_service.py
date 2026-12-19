"""任务执行租约、fencing 与 PostgreSQL advisory lock。

正确性只依赖 PostgreSQL，不再依赖 Redis：

1. **advisory lock**：同一 task 的图执行全程持有 session 级 advisory lock；
   worker 崩溃导致连接断开时由 PostgreSQL 自动释放，不会留下永久锁。
2. **lease**：只有 `status=queued`、动作非 idle、动作版本匹配且当前无有效租约的任务
   可以被原子认领；认领时同事务把任务置为 `running`。执行期间按 TTL/3 心跳续租，
   只有 `running` 且 token 匹配才续租成功；过期后由恢复扫描重新入队。
3. **fencing**：所有结果写入都校验 `lease_token`；旧 Worker 写入直接抛
   `LeaseLost`，零写入。
4. **analysis action**：`tasks.action` + `action_version` 持久化“下一次要做什么”，
   队列消息只携带 `task_id` 与 `action_version`，迟到/重复消息按版本号跳过。
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.db.models.enums import TaskStatus
from app.db.models.workflow import Task
from app.db.session import Database

logger = logging.getLogger(__name__)

ACTION_IDLE = "idle"
ACTION_RUN = "run"
ACTION_CLARIFY_RESUME = "clarify_resume"
ACTION_APPROVAL_RESUME = "approval_resume"
VALID_ACTIONS = frozenset(
    {ACTION_IDLE, ACTION_RUN, ACTION_CLARIFY_RESUME, ACTION_APPROVAL_RESUME}
)

# 当前异步上下文正在持有的租约 token：图节点（execute）用它给执行台账写入加 fence
CURRENT_LEASE_TOKEN: ContextVar[str | None] = ContextVar(
    "current_lease_token", default=None
)

TERMINAL_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
)


class LeaseLost(Exception):
    """当前 Worker 不再持有任务租约：必须放弃写入（旧 Worker fencing）。"""

    code = "LEASE_LOST"

    def __init__(self, task_id: str, message: str = "任务租约已失效，拒绝写入") -> None:
        self.task_id = task_id
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class TaskLease:
    task_id: uuid.UUID
    owner: str
    token: str
    expires_at: datetime


def default_owner() -> str:
    """租约持有者标识（主机:进程，最长 64 字符，不含敏感信息）。"""
    raw = f"{socket.gethostname()}:{os.getpid()}"
    return raw[:64]


def _advisory_key(task_id: uuid.UUID) -> str:
    return f"task_run:{task_id}"


@asynccontextmanager
async def task_advisory_lock(
    database: Database, task_id: uuid.UUID
) -> AsyncIterator[bool]:
    """在独立连接上持有 session 级 advisory lock，直到退出或连接断开。"""
    key = _advisory_key(task_id)
    async with database.engine.connect() as connection:
        acquired = bool(
            await connection.scalar(
                select(func.pg_try_advisory_lock(func.hashtext(key)))
            )
        )
        # 会话级 advisory lock 在事务提交后仍然持有；必须结束事务，
        # 否则 "idle in transaction" 会阻塞 checkpointer 的 CREATE INDEX CONCURRENTLY。
        await connection.commit()
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    await connection.scalar(
                        select(func.pg_advisory_unlock(func.hashtext(key)))
                    )
                    await connection.commit()
                except Exception:  # 连接已断开时由 PostgreSQL 自动释放
                    logger.warning(
                        "lease.unlock_failed",
                        extra={"event": "lease", "task_id": str(task_id)},
                    )


async def claim_task_lease(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    owner: str,
    ttl_seconds: int,
    expected_action: str | None = None,
    expected_version: int | None = None,
) -> TaskLease | None:
    """原子抢占租约：仅当租约为空或已过期且任务未终态时成功。"""
    now = clock.now()
    token = uuid.uuid4().hex
    expires_at = now + timedelta(seconds=ttl_seconds)
    conditions = [
        Task.id == task_id,
        Task.status == TaskStatus.QUEUED,
        Task.action != ACTION_IDLE,
        (Task.lease_expires_at.is_(None)) | (Task.lease_expires_at < now),
    ]
    if expected_action is not None:
        conditions.append(Task.action == expected_action)
    if expected_version is not None:
        conditions.append(Task.action_version == expected_version)
    result = await session.execute(
        update(Task)
        .where(*conditions)
        .values(
            status=TaskStatus.RUNNING,
            lease_owner=owner,
            lease_token=token,
            lease_expires_at=expires_at,
        )
        .returning(Task.lease_token)
    )
    claimed = result.scalar_one_or_none()
    if claimed is None:
        return None
    await session.flush()
    return TaskLease(task_id=task_id, owner=owner, token=str(claimed), expires_at=expires_at)


async def renew_task_lease(
    session: AsyncSession, *, task_id: uuid.UUID, token: str, ttl_seconds: int
) -> bool:
    """心跳续租：只有 running 且当前 token 持有者成功。"""
    now = clock.now()
    result = await session.execute(
        update(Task)
        .where(
            Task.id == task_id,
            Task.lease_token == token,
            Task.status == TaskStatus.RUNNING,
        )
        .values(lease_expires_at=now + timedelta(seconds=ttl_seconds))
    )
    await session.flush()
    return bool(getattr(result, "rowcount", 0))


async def requeue_expired_lease(session: AsyncSession, task_id: uuid.UUID) -> bool:
    """恢复扫描用：running 且租约已过期/缺失的任务重新入队（保留 action/version）。"""
    now = clock.now()
    result = await session.execute(
        update(Task)
        .where(
            Task.id == task_id,
            Task.status == TaskStatus.RUNNING,
            (Task.lease_expires_at.is_(None)) | (Task.lease_expires_at < now),
        )
        .values(
            status=TaskStatus.QUEUED,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
        )
    )
    await session.flush()
    return bool(getattr(result, "rowcount", 0))


async def abandon_task_lease(
    session: AsyncSession, *, task_id: uuid.UUID, token: str
) -> bool:
    """主动放弃租约：任务仍是 running 且 token 匹配时回退 queued，避免
    “非终态 running + lease=NULL” 永久卡死。已投影/已终结的任务不受影响。"""
    result = await session.execute(
        update(Task)
        .where(
            Task.id == task_id,
            Task.status == TaskStatus.RUNNING,
            Task.lease_token == token,
        )
        .values(
            status=TaskStatus.QUEUED,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
        )
    )
    await session.flush()
    return bool(getattr(result, "rowcount", 0))


async def release_task_lease(
    session: AsyncSession, *, task_id: uuid.UUID, token: str
) -> None:
    """主动释放租约；token 不匹配时不动（避免释放接管者的租约）。"""
    await session.execute(
        update(Task)
        .where(Task.id == task_id, Task.lease_token == token)
        .values(lease_owner=None, lease_token=None, lease_expires_at=None)
    )
    await session.flush()


async def assert_task_lease(
    session: AsyncSession, *, task_id: uuid.UUID, token: str, lock: bool = True
) -> Task:
    """校验并返回任务行；token 不匹配或已过期抛 `LeaseLost`（不写任何数据）。"""
    stmt = select(Task).where(Task.id == task_id)
    if lock:
        stmt = stmt.with_for_update()
    task = await session.scalar(stmt)
    if task is None or task.lease_token != token:
        raise LeaseLost(str(task_id))
    if task.lease_expires_at is not None and task.lease_expires_at < clock.now():
        raise LeaseLost(str(task_id), "任务租约已过期，拒绝写入")
    return task


async def begin_action(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    action: str,
    clarify_input: dict[str, object] | None = None,
    clarify_token: str | None = None,
) -> int:
    """记录下一次动作并递增版本号（调用方负责提交）。"""
    if action not in VALID_ACTIONS:
        raise ValueError(f"未知任务动作：{action}")
    task = await session.get(Task, task_id, with_for_update=True)
    if task is None:
        raise LookupError(f"任务 {task_id} 不存在")
    task.action = action
    task.action_version = int(task.action_version) + 1
    task.clarify_input = dict(clarify_input) if clarify_input is not None else None
    task.clarify_token = clarify_token
    await session.flush()
    return int(task.action_version)


async def consume_clarify_token(
    session: AsyncSession, *, task_id: uuid.UUID, resume_token: str, values: dict[str, object]
) -> int:
    """原子接受一次 clarify 补充：同一个 token 只能成功一次。"""
    result = await session.execute(
        update(Task)
        .where(
            Task.id == task_id,
            Task.status == TaskStatus.WAITING_INPUT,
            Task.clarify_token == resume_token,
        )
        .values(
            status=TaskStatus.QUEUED,
            action=ACTION_CLARIFY_RESUME,
            action_version=Task.action_version + 1,
            clarify_token=None,
            clarify_input=dict(values),
        )
        .returning(Task.action_version)
    )
    version = result.scalar_one_or_none()
    if version is None:
        return 0
    await session.flush()
    return int(version)
