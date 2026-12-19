"""历史任务数据修复迁移的真实数据库测试（OPS-004-R2）。

在独立临时数据库中先升级到修复前 revision，插入历史 running/queued/waiting_input/
terminal 数据，再升级到 head，验证：
1. running → queued + action=run/version=1 + 清租约；
2. waiting_input 补齐唯一 clarify_token 与 pending.resume_token；
3. queued/terminal 语义正确；
4. 升级后可被恢复扫描/租约认领/clarify token 正常使用。
"""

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

from app.core.config import AppEnv, Settings
from app.db.models.enums import TaskStatus
from app.db.session import Database
from app.services import lease_service as lease

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
PRE_REPAIR_REVISION = "b3e9f1c5d7a2"
BASE_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://opspilot:Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya@127.0.0.1:15432/opspilot",
)


def _admin_dsn() -> str:
    prefix, _ = BASE_DATABASE_URL.rsplit("/", 1)
    return f"{prefix}/postgres".replace("postgresql+asyncpg://", "postgresql://")


def _database_url(db_name: str) -> str:
    prefix, _ = BASE_DATABASE_URL.rsplit("/", 1)
    return f"{prefix}/{db_name}"


def _alembic_config(url: str) -> Config:
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["sqlalchemy_url"] = url
    return config


def _run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


async def _create_database(db_name: str) -> None:
    conn = await asyncpg.connect(_admin_dsn())
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()


async def _seed_historical_rows(dsn: str) -> dict[str, uuid.UUID]:
    ids = {
        "running": uuid.uuid4(),
        "queued": uuid.uuid4(),
        "waiting_input": uuid.uuid4(),
        "succeeded": uuid.uuid4(),
    }
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO users (id, username, display_name, email) "
            "VALUES (1, 'hist-user', '历史用户', 'hist@example.com')"
        )
        for name, task_id in ids.items():
            status = {
                "running": "running",
                "queued": "queued",
                "waiting_input": "waiting_input",
                "succeeded": "succeeded",
            }[name]
            await conn.execute(
                """
                INSERT INTO tasks
                    (id, user_id, input_text, status, action, action_version,
                     pending, clarify_token, lease_owner, lease_token, lease_expires_at)
                VALUES ($1, 1, $2, $3, 'idle', 0, '{}'::jsonb, NULL, NULL, NULL, NULL)
                """,
                task_id,
                f"历史任务 {name}",
                status,
            )
    finally:
        await conn.close()
    return ids


async def _fetch(dsn: str, task_id: uuid.UUID) -> dict[str, object]:
    conn = await asyncpg.connect(dsn)
    try:
        row = await conn.fetchrow(
            "SELECT status, action, action_version, lease_owner, lease_token, "
            "clarify_token, pending FROM tasks WHERE id = $1",
            task_id,
        )
    finally:
        await conn.close()
    assert row is not None
    data = dict(row)
    if isinstance(data.get("pending"), str):
        data["pending"] = json.loads(data["pending"])
    return data


def _settings(url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnv.TEST,
        auth_mode="dev_header",
        database_url=url,
        redis_url=(
            "redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:6379/0"
        ),
        admin_token=os.getenv(
            "TEST_ADMIN_TOKEN", "Zq7Rm2Xv9Kp4Lw8Nc3Vb6Ht1Js5Gd0Fy"
        ),
        mcp_service_token="Xr4Km8Qp2Zv7Nc3Wb9Lt5Hs1Jd6Gf0Ya",
        mcp_user_token_secret="Wm6Qz2Vr9Kp4Xc8Nb3Lt7Hs1Jd5Gf0Ya",
        postgres_password=os.getenv(
            "TEST_POSTGRES_PASSWORD", "Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
        ),
        redis_password=os.getenv(
            "TEST_REDIS_PASSWORD", "Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya"
        ),
    )


def test_historical_tasks_are_repaired_and_resumable() -> None:
    db_name = f"opspilot_mig_{uuid.uuid4().hex[:10]}"
    _run(_create_database(db_name))
    url = _database_url(db_name)
    dsn = url.replace("postgresql+asyncpg://", "postgresql://")

    # 修复前 revision：插入历史数据，再升级到 head
    command.upgrade(_alembic_config(url), PRE_REPAIR_REVISION)
    ids = _run(_seed_historical_rows(dsn))
    command.upgrade(_alembic_config(url), "head")

    running = _run(_fetch(dsn, ids["running"]))
    assert running["status"] == TaskStatus.QUEUED.value
    assert running["action"] == "run"
    assert running["action_version"] == 1
    assert running["lease_owner"] is None
    assert running["lease_token"] is None

    queued = _run(_fetch(dsn, ids["queued"]))
    assert queued["status"] == TaskStatus.QUEUED.value
    assert queued["action"] == "run"
    assert queued["action_version"] == 1

    waiting = _run(_fetch(dsn, ids["waiting_input"]))
    assert waiting["status"] == TaskStatus.WAITING_INPUT.value
    assert waiting["clarify_token"]
    assert waiting["pending"]["resume_token"] == waiting["clarify_token"]
    assert waiting["pending"]["round"] == 1
    assert waiting["action"] == "idle"

    succeeded = _run(_fetch(dsn, ids["succeeded"]))
    assert succeeded["status"] == TaskStatus.SUCCEEDED.value
    assert succeeded["action"] == "idle"
    assert succeeded["lease_token"] is None

    # 升级后：历史 running 可被租约认领，历史 clarify token 可被原子消费
    async def _resume_flow() -> None:
        database = Database(_settings(url))
        try:
            async with database.session() as session:
                claimed = await lease.claim_task_lease(
                    session,
                    task_id=ids["running"],
                    owner="migration-test",
                    ttl_seconds=30,
                    expected_action="run",
                    expected_version=1,
                )
                assert claimed is not None
            async with database.session() as session:
                version = await lease.consume_clarify_token(
                    session,
                    task_id=ids["waiting_input"],
                    resume_token=str(waiting["clarify_token"]),
                    values={"target_user": "carol"},
                )
                assert version == 1
        finally:
            await database.dispose()

    _run(_resume_flow())

    async def _verify_consumed() -> dict[str, object]:
        conn = await asyncpg.connect(dsn)
        try:
            row = await conn.fetchrow(
                "SELECT status, action, action_version FROM tasks WHERE id = $1",
                ids["waiting_input"],
            )
        finally:
            await conn.close()
        assert row is not None
        return dict(row)

    consumed = _run(_verify_consumed())
    assert consumed["status"] == TaskStatus.QUEUED.value
    assert consumed["action"] == "clarify_resume"
    assert consumed["action_version"] == 1
