"""业务唯一索引迁移回归：无重复成功、有重复中止且不改数据、清理后可重跑。"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.core.config import AppEnv, Settings
from app.core.ids import payload_hash
from app.db.models.enums import RequestStatus, RequestType, TaskStatus
from app.db.models.workflow import OpRequest, Task
from app.db.session import Database

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
BASE_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://opspilot:TestOnly-Postgres-Password-2026@127.0.0.1:15432/opspilot",
)
PREVIOUS_REVISION = "4f8a2c1d9e70"
INDEX_NAME = "uq_op_request_task_type_payload"


def _admin_dsn() -> str:
    prefix, _ = BASE_DATABASE_URL.rsplit("/", 1)
    return f"{prefix}/postgres".replace("postgresql+asyncpg://", "postgresql://")


def _test_url(db_name: str) -> str:
    prefix, _ = BASE_DATABASE_URL.rsplit("/", 1)
    return f"{prefix}/{db_name}"


async def _create_database(db_name: str) -> None:
    conn = await asyncpg.connect(_admin_dsn())
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()


async def _drop_database(db_name: str) -> None:
    conn = await asyncpg.connect(_admin_dsn())
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1",
            db_name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
    finally:
        await conn.close()


def _alembic_config(url: str) -> Config:
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["sqlalchemy_url"] = url
    return config


def _settings(url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        auth_mode="dev_header",
        database_url=url,
        redis_url="redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:16379/0",
        redis_key_prefix="opspilot-migration-test",
        db_pool_size=2,
        db_max_overflow=0,
    )


def _insert_duplicates(url: str) -> tuple[uuid.UUID, int, int]:
    async def _run() -> tuple[uuid.UUID, int, int]:
        database = Database(_settings(url))
        try:
            async with database.session() as session:
                from app.services.seed_service import seed_all

                await seed_all(session)
                task_id = uuid.uuid4()
                session.add(
                    Task(
                        id=task_id,
                        user_id=2,
                        project_id=2,
                        input_text="迁移重复数据测试",
                        status=TaskStatus.WAITING_APPROVAL,
                    )
                )
                await session.flush()
                payload = {
                    "service_name": "order-service",
                    "env": "staging",
                    "version": "v1.4.2",
                    "rollback_version": None,
                }
                first = OpRequest(
                    request_no=f"CHG-DUP-{uuid.uuid4().hex[:8]}",
                    task_id=task_id,
                    type=RequestType.DEPLOY,
                    project_id=2,
                    applicant_id=2,
                    payload=payload,
                    payload_hash=payload_hash(payload),
                    status=RequestStatus.PENDING_APPROVAL,
                    risk_level=2,
                    approval_required=True,
                    policy_report={},
                )
                second = OpRequest(
                    request_no=f"CHG-DUP-{uuid.uuid4().hex[:8]}",
                    task_id=task_id,
                    type=RequestType.DEPLOY,
                    project_id=2,
                    applicant_id=2,
                    payload=dict(payload),
                    payload_hash=payload_hash(payload),
                    status=RequestStatus.APPROVED,
                    risk_level=2,
                    approval_required=True,
                    policy_report={},
                )
                session.add_all([first, second])
                await session.flush()
                return task_id, int(first.id), int(second.id)
        finally:
            await database.dispose()

    return asyncio.run(_run())


def _row_snapshot(url: str, ids: list[int]) -> list[tuple[int, str, str]]:
    async def _run() -> list[tuple[int, str, str]]:
        database = Database(_settings(url))
        try:
            async with database.session() as session:
                rows = list(
                    (
                        await session.scalars(
                            select(OpRequest)
                            .where(OpRequest.id.in_(ids))
                            .order_by(OpRequest.id)
                        )
                    ).all()
                )
                return [
                    (int(row.id), row.status.value, str(row.payload_hash))
                    for row in rows
                ]
        finally:
            await database.dispose()

    return asyncio.run(_run())


def _delete_one(url: str, request_id: int) -> None:
    async def _run() -> None:
        database = Database(_settings(url))
        try:
            async with database.session() as session:
                row = await session.get(OpRequest, request_id)
                assert row is not None
                await session.delete(row)
        finally:
            await database.dispose()

    asyncio.run(_run())


def _index_exists(url: str) -> bool:
    async def _run() -> bool:
        conn = await asyncpg.connect(
            url.replace("postgresql+asyncpg://", "postgresql://")
        )
        try:
            return bool(
                await conn.fetchval(
                    "SELECT 1 FROM pg_indexes "
                    "WHERE tablename = 'op_requests' AND indexname = $1",
                    INDEX_NAME,
                )
            )
        finally:
            await conn.close()

    return asyncio.run(_run())


def _insert_permission_requests(
    url: str, payloads: list[dict[str, object]]
) -> tuple[uuid.UUID, list[int]]:
    async def _run() -> tuple[uuid.UUID, list[int]]:
        database = Database(_settings(url))
        try:
            async with database.session() as session:
                from app.services.seed_service import seed_all

                await seed_all(session)
                task_id = uuid.uuid4()
                session.add(
                    Task(
                        id=task_id,
                        user_id=1,
                        project_id=2,
                        input_text="权限 payload 迁移测试",
                        status=TaskStatus.WAITING_APPROVAL,
                    )
                )
                await session.flush()
                ids: list[int] = []
                for payload in payloads:
                    row = OpRequest(
                        request_no=f"REQ-PERM-{uuid.uuid4().hex[:8]}",
                        task_id=task_id,
                        type=RequestType.PERMISSION,
                        project_id=2,
                        applicant_id=1,
                        payload=payload,
                        payload_hash=payload_hash(payload),
                        status=RequestStatus.PENDING_APPROVAL,
                        risk_level=2,
                        approval_required=True,
                        policy_report={},
                    )
                    session.add(row)
                    await session.flush()
                    ids.append(int(row.id))
                return task_id, ids
        finally:
            await database.dispose()

    return asyncio.run(_run())


def _permission_snapshot(
    url: str, ids: list[int]
) -> list[tuple[int, list[str], str]]:
    async def _run() -> list[tuple[int, list[str], str]]:
        database = Database(_settings(url))
        try:
            async with database.session() as session:
                rows = list(
                    (
                        await session.scalars(
                            select(OpRequest)
                            .where(OpRequest.id.in_(ids))
                            .order_by(OpRequest.id)
                        )
                    ).all()
                )
                return [
                    (int(row.id), list(row.payload["codes"]), str(row.payload_hash))
                    for row in rows
                ]
        finally:
            await database.dispose()

    return asyncio.run(_run())


def test_migration_accepts_clean_data_and_rejects_duplicates() -> None:
    db_name = f"opspilot_migration_{uuid.uuid4().hex[:8]}"
    asyncio.run(_create_database(db_name))
    url = _test_url(db_name)
    config = _alembic_config(url)
    try:
        # 1) 无历史重复数据：升级成功，且模型与迁移无漂移
        command.upgrade(config, "head")
        assert _index_exists(url)
        command.check(config)

        # 2) 回到引入唯一索引前的版本，构造两条相同业务键的历史数据
        command.downgrade(config, PREVIOUS_REVISION)
        assert not _index_exists(url)
        _, first_id, second_id = _insert_duplicates(url)
        before = _row_snapshot(url, [first_id, second_id])
        assert len(before) == 2

        # 3) 再次升级：必须中止，输出诊断信息，且不删除/修改原数据
        with pytest.raises(Exception) as excinfo:
            command.upgrade(config, "head")
        message = str(excinfo.value)
        assert "违反业务唯一键" in message
        assert str(first_id) in message or str(second_id) in message
        assert _row_snapshot(url, [first_id, second_id]) == before

        # 4) 人工清理后重新升级成功
        _delete_one(url, first_id)
        command.upgrade(config, "head")
        assert _index_exists(url)
        assert _row_snapshot(url, [second_id]) == [
            row for row in before if row[0] == second_id
        ]
    finally:
        asyncio.run(_drop_database(db_name))


def test_permission_payload_normalization_migration() -> None:
    db_name = f"opspilot_migration_perm_{uuid.uuid4().hex[:8]}"
    asyncio.run(_create_database(db_name))
    url = _test_url(db_name)
    config = _alembic_config(url)
    normalized_payload = {
        "target_user": "erin",
        "codes": ["deploy.request", "deploy.trigger"],
        "expires_at": None,
    }
    try:
        command.upgrade(config, "head")

        # 1) 单个历史权限申请：升级后 codes 去重排序、哈希重算
        command.downgrade(config, "b7c3e9d1a240")
        _, [single_id] = _insert_permission_requests(
            url,
            [
                {
                    "target_user": "erin",
                    "codes": ["deploy.trigger", "deploy.request", "deploy.trigger"],
                    "expires_at": None,
                }
            ],
        )
        command.upgrade(config, "head")
        assert _permission_snapshot(url, [single_id]) == [
            (
                single_id,
                ["deploy.request", "deploy.trigger"],
                payload_hash(normalized_payload),
            )
        ]

        # 2) 规范化后会发生业务键冲突：迁移中止且不修改数据
        command.downgrade(config, "b7c3e9d1a240")
        _, [first_id, second_id] = _insert_permission_requests(
            url,
            [
                {
                    "target_user": "erin",
                    "codes": ["deploy.trigger", "deploy.request"],
                    "expires_at": None,
                },
                {
                    "target_user": "erin",
                    "codes": ["deploy.request", "deploy.trigger"],
                    "expires_at": None,
                },
            ],
        )
        before = _permission_snapshot(url, [first_id, second_id])
        with pytest.raises(Exception) as excinfo:
            command.upgrade(config, "head")
        message = str(excinfo.value)
        assert "冲突" in message
        assert str(first_id) in message or str(second_id) in message
        assert _permission_snapshot(url, [first_id, second_id]) == before

        # 3) 人工清理一条后重新升级成功
        _delete_one(url, first_id)
        command.upgrade(config, "head")
        assert _permission_snapshot(url, [second_id]) == [
            (
                second_id,
                ["deploy.request", "deploy.trigger"],
                payload_hash(normalized_payload),
            )
        ]
    finally:
        asyncio.run(_drop_database(db_name))
