from __future__ import annotations

import asyncio
import json

import asyncpg
import pytest
from conftest import ADMIN_TOKEN
from fastapi.testclient import TestClient

from app.api.v1 import admin as admin_api
from app.main import create_app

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


async def _fetch_audits(dsn: str, action: str) -> list[dict[str, object]]:
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT action, target_type, target_id, actor_type, actor_id, detail "
            "FROM audit_logs WHERE action = $1 ORDER BY id",
            action,
        )
    finally:
        await conn.close()
    result: list[dict[str, object]] = []
    for row in rows:
        detail = row["detail"]
        result.append(
            {
                **dict(row),
                "detail": json.loads(detail) if isinstance(detail, str) else detail,
            }
        )
    return result


def test_seed_is_idempotent_and_audited(clean_db: None, client: TestClient, db_dsn: str) -> None:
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
    assert ADMIN_TOKEN not in first.text

    second = client.post("/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert second.status_code == 200
    assert set(second.json()["created"].values()) == {0}

    users = client.get("/api/v1/users", headers=USER_HEADERS).json()
    assert users["total"] == 8

    audits = asyncio.run(_fetch_audits(db_dsn, "admin.seed.completed"))
    assert len(audits) == 2
    assert audits[0]["actor_type"] == "system"
    assert audits[0]["actor_id"] is None
    assert audits[0]["target_type"] == "admin"
    assert audits[0]["target_id"] == "seed"
    assert audits[0]["detail"] == {
        "users": 8,
        "projects": 3,
        "members": 12,
        "quotas": 8,
        "resources": 20,
        "deployments": 6,
        "permissions": 5,
    }
    assert ADMIN_TOKEN not in json.dumps(audits)


def test_seed_requires_admin_token(clean_db: None, client: TestClient) -> None:
    assert client.post("/api/v1/admin/seed").status_code == 403
    assert (
        client.post("/api/v1/admin/seed", headers={"X-Admin-Token": "wrong"}).status_code == 403
    )
    # 普通用户身份不能替代管理员令牌
    assert (
        client.post("/api/v1/admin/seed", headers=USER_HEADERS).status_code == 403
    )
    # dev_header 模式不解析 Bearer，JWT 也不能替代管理员令牌
    assert (
        client.post(
            "/api/v1/admin/seed", headers={"Authorization": "Bearer forged-token"}
        ).status_code
        == 403
    )


def test_reset_deletes_workflow_rows_keeps_audit_and_master_data(
    seeded_client: TestClient, db_dsn: str
) -> None:
    asyncio.run(_insert_workflow_rows(db_dsn))
    audits_before = asyncio.run(_count(db_dsn, "audit_logs"))

    response = seeded_client.post(
        "/api/v1/admin/reset", headers={"X-Admin-Token": ADMIN_TOKEN}
    )

    assert response.status_code == 200
    assert ADMIN_TOKEN not in response.text
    deleted = response.json()["deleted"]
    assert deleted["tasks"] == 1
    assert deleted["op_requests"] == 0
    # reset 不再清审计，响应里也不再声称删除审计
    assert "audit_logs" not in deleted

    assert asyncio.run(_count(db_dsn, "tasks")) == 0
    # 历史审计保留（含 seed.test 与之前的管理审计），并新增一条 reset 审计
    assert asyncio.run(_count(db_dsn, "audit_logs")) == audits_before + 1
    historical = asyncio.run(_fetch_audits(db_dsn, "seed.test"))
    assert len(historical) == 1
    resets = asyncio.run(_fetch_audits(db_dsn, "admin.reset.completed"))
    assert len(resets) == 1
    assert resets[0]["actor_type"] == "system"
    assert resets[0]["target_id"] == "reset"
    assert resets[0]["detail"] == {
        "executions": 0,
        "approvals": 0,
        "op_requests": 0,
        "task_events": 0,
        "tasks": 1,
    }

    users = seeded_client.get("/api/v1/users", headers=USER_HEADERS).json()
    assert users["total"] == 8
    deployments = seeded_client.get(
        "/api/v1/deployments", headers=USER_HEADERS, params={"limit": 100}
    ).json()
    assert deployments["total"] == 6


def test_repeated_reset_and_seed_keep_previous_admin_audits(
    seeded_client: TestClient, db_dsn: str
) -> None:
    for _ in range(2):
        assert (
            seeded_client.post(
                "/api/v1/admin/reset", headers={"X-Admin-Token": ADMIN_TOKEN}
            ).status_code
            == 200
        )
    assert len(asyncio.run(_fetch_audits(db_dsn, "admin.reset.completed"))) == 2

    # reset 后重新 seed：主数据仍是幂等，之前的审计不被删除
    assert (
        seeded_client.post(
            "/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN}
        ).status_code
        == 200
    )
    assert len(asyncio.run(_fetch_audits(db_dsn, "admin.reset.completed"))) == 2
    assert len(asyncio.run(_fetch_audits(db_dsn, "admin.seed.completed"))) >= 2


def test_seed_failure_rolls_back_and_writes_no_audit(
    clean_db: None, client: TestClient, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = admin_api.seed_all

    async def failing_seed(session: object) -> object:
        await original(session)  # type: ignore[arg-type]
        raise RuntimeError("seed interrupted before commit")

    monkeypatch.setattr(admin_api, "seed_all", failing_seed)

    with pytest.raises(RuntimeError):
        client.post("/api/v1/admin/seed", headers={"X-Admin-Token": ADMIN_TOKEN})

    # 整个事务回滚：没有主数据，也没有完成审计
    assert asyncio.run(_count(db_dsn, "users")) == 0
    assert asyncio.run(_count(db_dsn, "audit_logs")) == 0


def test_reset_failure_rolls_back_and_writes_no_audit(
    seeded_client: TestClient, db_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(_insert_workflow_rows(db_dsn))
    tasks_before = asyncio.run(_count(db_dsn, "tasks"))
    audits_before = asyncio.run(_count(db_dsn, "audit_logs"))

    original = admin_api.reset_workflow_data

    async def failing_reset(session: object) -> object:
        await original(session)  # type: ignore[arg-type]
        raise RuntimeError("reset interrupted before commit")

    monkeypatch.setattr(admin_api, "reset_workflow_data", failing_reset)

    with pytest.raises(RuntimeError):
        seeded_client.post(
            "/api/v1/admin/reset", headers={"X-Admin-Token": ADMIN_TOKEN}
        )

    assert asyncio.run(_count(db_dsn, "tasks")) == tasks_before
    assert asyncio.run(_count(db_dsn, "audit_logs")) == audits_before
    assert asyncio.run(_fetch_audits(db_dsn, "admin.reset.completed")) == []


def test_demo_admin_disabled_returns_404_and_hidden_from_openapi(
    settings: object,
) -> None:
    disabled = settings.model_copy(update={"demo_admin_enabled": False})  # type: ignore[attr-defined]
    app = create_app(disabled)  # type: ignore[arg-type]
    client = TestClient(app)

    for path in ("/api/v1/admin/seed", "/api/v1/admin/reset"):
        response = client.post(path, headers={"X-Admin-Token": ADMIN_TOKEN})
        assert response.status_code == 404
        assert path not in client.get("/openapi.json").json()["paths"]


def test_demo_admin_enabled_registers_routes_in_openapi(
    settings: object,
) -> None:
    enabled = settings.model_copy(update={"demo_admin_enabled": True})  # type: ignore[attr-defined]
    app = create_app(enabled)  # type: ignore[arg-type]
    client = TestClient(app)

    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/admin/seed" in paths
    assert "/api/v1/admin/reset" in paths
