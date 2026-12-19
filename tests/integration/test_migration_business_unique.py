"""业务唯一索引迁移回归：无重复成功、有重复中止且不改数据、清理后可重跑。"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config

from app.core.ids import payload_hash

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


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


async def _insert_historical_context(
    conn: asyncpg.Connection, *, input_text: str
) -> tuple[int, int, uuid.UUID]:
    """仅使用历史 revision 已存在的列创建测试依赖，不加载当前版本 ORM。"""
    suffix = uuid.uuid4().hex[:10]
    user_id = int(
        await conn.fetchval(
            "INSERT INTO users "
            "(username, display_name, email, department, is_active) "
            "VALUES ($1, $2, $3, NULL, true) RETURNING id",
            f"hist-user-{suffix}",
            "历史测试用户",
            f"hist-{suffix}@example.com",
        )
    )
    project_id = int(
        await conn.fetchval(
            "INSERT INTO projects (code, name, env, owner_id) "
            "VALUES ($1, $2, 'staging', $3) RETURNING id",
            f"hist-{suffix}",
            "历史迁移测试项目",
            user_id,
        )
    )
    task_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tasks (id, user_id, project_id, input_text, status) "
        "VALUES ($1, $2, $3, $4, 'waiting_approval')",
        task_id,
        user_id,
        project_id,
        input_text,
    )
    return user_id, project_id, task_id


def _insert_duplicates(url: str) -> tuple[uuid.UUID, int, int]:
    async def _run() -> tuple[uuid.UUID, int, int]:
        conn = await asyncpg.connect(_dsn(url))
        try:
            user_id, project_id, task_id = await _insert_historical_context(
                conn, input_text="迁移重复数据测试"
            )
            payload = {
                "service_name": "order-service",
                "env": "staging",
                "version": "v1.4.2",
                "rollback_version": None,
            }
            fingerprint = payload_hash(payload)
            ids: list[int] = []
            for status in ("pending_approval", "approved"):
                ids.append(
                    int(
                        await conn.fetchval(
                            "INSERT INTO op_requests "
                            "(request_no, task_id, type, project_id, applicant_id, payload, "
                            " payload_hash, status, risk_level, approval_required, "
                            " policy_report, version) "
                            "VALUES ($1, $2, 'deploy', $3, $4, $5::jsonb, $6, $7, "
                            "        2, true, '{}'::jsonb, 0) RETURNING id",
                            f"CHG-DUP-{uuid.uuid4().hex[:8]}",
                            task_id,
                            project_id,
                            user_id,
                            json.dumps(payload, ensure_ascii=False),
                            fingerprint,
                            status,
                        )
                    )
                )
            return task_id, ids[0], ids[1]
        finally:
            await conn.close()

    return asyncio.run(_run())


def _row_snapshot(url: str, ids: list[int]) -> list[tuple[int, str, str]]:
    async def _run() -> list[tuple[int, str, str]]:
        conn = await asyncpg.connect(_dsn(url))
        try:
            rows = await conn.fetch(
                "SELECT id, status, payload_hash FROM op_requests "
                "WHERE id = ANY($1::bigint[]) ORDER BY id",
                ids,
            )
            return [(int(row["id"]), str(row["status"]), str(row["payload_hash"])) for row in rows]
        finally:
            await conn.close()

    return asyncio.run(_run())


def _delete_one(url: str, request_id: int) -> None:
    async def _run() -> None:
        conn = await asyncpg.connect(_dsn(url))
        try:
            deleted = await conn.fetchval(
                "DELETE FROM op_requests WHERE id = $1 RETURNING id", request_id
            )
            assert deleted is not None
        finally:
            await conn.close()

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
        conn = await asyncpg.connect(_dsn(url))
        try:
            user_id, project_id, task_id = await _insert_historical_context(
                conn, input_text="权限 payload 迁移测试"
            )
            ids: list[int] = []
            for payload in payloads:
                ids.append(
                    int(
                        await conn.fetchval(
                            "INSERT INTO op_requests "
                            "(request_no, task_id, type, project_id, applicant_id, payload, "
                            " payload_hash, status, risk_level, approval_required, "
                            " policy_report, version) "
                            "VALUES ($1, $2, 'permission', $3, $4, $5::jsonb, $6, "
                            "        'pending_approval', 2, true, '{}'::jsonb, 0) "
                            "RETURNING id",
                            f"REQ-PERM-{uuid.uuid4().hex[:8]}",
                            task_id,
                            project_id,
                            user_id,
                            json.dumps(payload, ensure_ascii=False),
                            payload_hash(payload),
                        )
                    )
                )
            return task_id, ids
        finally:
            await conn.close()

    return asyncio.run(_run())


def _permission_snapshot(
    url: str, ids: list[int]
) -> list[tuple[int, list[str], str]]:
    async def _run() -> list[tuple[int, list[str], str]]:
        conn = await asyncpg.connect(_dsn(url))
        try:
            rows = await conn.fetch(
                "SELECT id, payload, payload_hash FROM op_requests "
                "WHERE id = ANY($1::bigint[]) ORDER BY id",
                ids,
            )
            result: list[tuple[int, list[str], str]] = []
            for row in rows:
                payload = row["payload"]
                if isinstance(payload, str):
                    payload = json.loads(payload)
                result.append(
                    (
                        int(row["id"]),
                        list(payload["codes"]),
                        str(row["payload_hash"]),
                    )
                )
            return result
        finally:
            await conn.close()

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
