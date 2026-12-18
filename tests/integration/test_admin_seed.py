from __future__ import annotations

import asyncio

import asyncpg
import pytest
from conftest import ADMIN_TOKEN
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration

USER_HEADERS = {"X-User-Id": "1"}


async def _insert_workflow_rows(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO tasks (id, user_id, input_text, status) "
            "VALUES (gen_random_uuid(), 1, '测试任务', 'queued')"
        )
        await conn.execute(
            "INSERT INTO audit_logs (actor_type, action, target_type, target_id) "
            "VALUES ('system', 'seed.test', 'task', '1')"
        )
    finally:
        await conn.close()


async def _count(dsn: str, table: str) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        value = await conn.fetchval(f"SELECT count(*) FROM {table}")
        return int(value or 0)
    finally:
        await conn.close()


def test_seed_is_idempotent(clean_db: None, client: TestClient) -> None:
    first = client.post("/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN})

    assert first.status_code == 200
    assert first.json()["created"] == {
        "users": 8,
        "projects": 3,
        "members": 12,
        "quotas": 8,
        "resources": 20,
        "deployments": 6,
        "permissions": 5,
    }

    second = client.post("/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert second.status_code == 200
    assert set(second.json()["created"].values()) == {0}

    users = client.get("/api/v1/users", headers=USER_HEADERS).json()
    assert users["total"] == 8


def test_seed_requires_admin_token(clean_db: None, client: TestClient) -> None:
    assert client.post("/api/v1/admin/seed").status_code == 403
    assert (
        client.post("/api/v1/admin/seed", headers={"X-Admin-Token": "wrong"}).status_code == 403
    )


def test_reset_deletes_workflow_rows_but_keeps_master_data(
    seeded_client: TestClient, db_dsn: str
) -> None:
    asyncio.run(_insert_workflow_rows(db_dsn))

    response = seeded_client.post(
        "/api/v1/admin/reset", headers={"X-Admin-Token": ADMIN_TOKEN}
    )

    assert response.status_code == 200
    deleted = response.json()["deleted"]
    assert deleted["tasks"] == 1
    assert deleted["audit_logs"] == 1
    assert deleted["op_requests"] == 0

    assert asyncio.run(_count(db_dsn, "tasks")) == 0
    users = seeded_client.get("/api/v1/users", headers=USER_HEADERS).json()
    assert users["total"] == 8
    deployments = seeded_client.get(
        "/api/v1/deployments", headers=USER_HEADERS, params={"limit": 100}
    ).json()
    assert deployments["total"] == 6
