"""数据完整性与迁移回归：#28 成员索引迁移往返、#29 申请单号删行后不复用。"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete

from app.db.models.enums import RequestStatus, RequestType, TaskStatus
from app.db.models.workflow import OpRequest, Task
from app.db.repositories.workflow import OpRequestRepository
from app.db.session import Database
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = ROOT / "alembic.ini"
MIGRATIONS_DIR = ROOT / "migrations"
BASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://opspilot:TestOnly-Postgres-Password-2026@127.0.0.1:15432/opspilot",
)


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _prefix(url: str) -> str:
    return url.rsplit("/", 1)[0]


async def _create_database(name: str) -> None:
    conn = await asyncpg.connect(_dsn(f"{_prefix(BASE_URL)}/postgres"))
    try:
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


async def _drop_database(name: str) -> None:
    conn = await asyncpg.connect(_dsn(f"{_prefix(BASE_URL)}/postgres"))
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    finally:
        await conn.close()


async def _has_index(url: str, index_name: str) -> bool:
    conn = await asyncpg.connect(_dsn(url))
    try:
        return bool(
            await conn.fetchval(
                "SELECT 1 FROM pg_indexes WHERE schemaname = 'public' AND indexname = $1",
                index_name,
            )
        )
    finally:
        await conn.close()


def test_migration_roundtrip_adds_member_index() -> None:
    name = f"opspilot_migr_{uuid.uuid4().hex[:8]}"
    url = f"{_prefix(BASE_URL)}/{name}"
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["sqlalchemy_url"] = url

    asyncio.run(_create_database(name))
    try:
        command.upgrade(config, "head")
        assert asyncio.run(_has_index(url, "ix_project_members_user_id"))

        command.downgrade(config, "base")
        assert not asyncio.run(_has_index(url, "ix_project_members_user_id"))

        command.upgrade(config, "head")
        assert asyncio.run(_has_index(url, "ix_project_members_user_id"))
    finally:
        asyncio.run(_drop_database(name))


async def test_request_no_uses_max_sequence_after_delete(
    settings: Any, clean_db: None
) -> None:
    """删除最新申请单后，新单号必须继续递增而不是复用旧序号。"""
    database = Database(settings)
    try:
        async with database.session() as session:
            await seed_all(session)
            task = Task(
                id=uuid.uuid4(),
                user_id=2,
                project_id=1,
                input_text="申请单号回归",
                status=TaskStatus.QUEUED,
            )
            session.add(task)
            await session.flush()
            for request_no in ("REQ-20261215-0001", "REQ-20261215-0002"):
                session.add(
                    OpRequest(
                        request_no=request_no,
                        task_id=task.id,
                        type=RequestType.RESOURCE,
                        project_id=1,
                        applicant_id=2,
                        payload={},
                        payload_hash=uuid.uuid4().hex,
                        status=RequestStatus.APPROVED,
                        risk_level=1,
                        approval_required=False,
                        policy_report={},
                    )
                )
            await session.flush()
            # 删除较早的单号：count 口径会得到 0002 与现存行冲突，最大序号口径应得 0003
            await session.execute(
                delete(OpRequest).where(OpRequest.request_no == "REQ-20261215-0001")
            )
            await session.flush()

            next_no = await OpRequestRepository(session).next_request_no(
                datetime(2026, 12, 15, tzinfo=UTC)
            )

        assert next_no == "REQ-20261215-0003"
    finally:
        await database.dispose()
