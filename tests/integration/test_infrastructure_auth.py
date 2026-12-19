"""OPS-002 真实认证基础设施集成测试。

连接环境提供的真实 PostgreSQL / Redis（测试库、测试 Redis key 前缀）：
- Redis 正确密码可 ping / 键值 / 锁 / 缓存 / Lua 释放，错误密码失败；
- Celery broker 实际连接成功、result backend 实际存储读取成功，错误密码失败；
- PostgreSQL 特殊字符密码经 asyncpg（SQLAlchemy 连接池）与 psycopg 连接成功；
- /readyz 对正确依赖返回 ok，对错误认证返回 degraded 且响应不含任何凭证。

运行前提：`TEST_DATABASE_URL` / `TEST_REDIS_URL` 指向带强密码的服务（或使用
conftest 中默认的测试地址）。未提供认证服务时应视为环境不满足，而不是放宽校验。
"""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import quote

import asyncpg
import psycopg
import pytest
import redis
from conftest import (
    TEST_ADMIN_TOKEN,
    TEST_MCP_SERVICE_TOKEN,
    TEST_MCP_USER_TOKEN_SECRET,
)
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError as KombuOperationalError

from app.core.config import AppEnv, Settings
from app.core.redis import RedisClient
from app.db.session import Database
from app.main import create_app
from app.worker.celery_app import build_celery_app

pytestmark = pytest.mark.integration

WRONG_REDIS_PASSWORD = "Mv7Kq2Xz9Rp4Lc8Nb3Wt6Hs1Jd5Gf0Ya"
WRONG_POSTGRES_PASSWORD = "Qz4Vm8Kp2Xr7Nc3Wb9Lt5Hs1Jd6Gf0Ya"
# 覆盖 @ : / ? # % + = 等 URI 保留字符；不含空白（空白已被强校验拒绝）
SPECIAL_PASSWORD = "P9@ss:w/rd?%#&+=Xk4Vm2Zq7Nb5Hj1Lc8"
SPECIAL_REDIS_PASSWORD = "Rk8@Vm3:/Xq?7#Zp%2+Nc6=Bt1Hs9Jd4Lf0Wy"


def clone_settings(base: Settings, **overrides: Any) -> Settings:
    """基于测试配置复制一份（保留服务地址与强凭证），只替换指定字段。"""
    params: dict[str, Any] = {
        "_env_file": None,
        "app_env": AppEnv.TEST,
        "admin_token": TEST_ADMIN_TOKEN,
        "mcp_service_token": TEST_MCP_SERVICE_TOKEN,
        "mcp_user_token_secret": TEST_MCP_USER_TOKEN_SECRET,
        "postgres_host": base.postgres_host,
        "postgres_port": base.postgres_port,
        "postgres_user": base.postgres_user,
        "postgres_password": base.postgres_password.get_secret_value(),
        "postgres_db": base.postgres_db,
        "redis_host": base.redis_host,
        "redis_port": base.redis_port,
        "redis_db": base.redis_db,
        "redis_username": base.redis_username,
        "redis_password": base.redis_password.get_secret_value(),
        # 显式清空兼容覆盖入口，确保测试走组件配置与真实的密码编码路径
        "database_url": "",
        "redis_url": "",
        "redis_key_prefix": base.redis_key_prefix,
    }
    params.update(overrides)
    return Settings(**params)


# ------------------------------ Redis ------------------------------


async def test_redis_client_authenticates_and_runs_lock_cache_lua(settings: Settings) -> None:
    client = RedisClient(settings)
    token = uuid.uuid4().hex
    lock_key = client.key("infra-test:lock", token)
    cache_key = client.key("infra-test:cache", token)
    try:
        assert await client.ping() is True

        # SET NX 锁 + Lua 比较持有者后释放（错误 token 不能释放）
        assert await client.set_nx(lock_key, token, ttl_seconds=30) is True
        assert await client.get_str(lock_key) == token
        assert await client.release_lock(lock_key, "someone-else") is False
        assert await client.release_lock(lock_key, token) is True
        assert await client.release_lock(lock_key, token) is False

        # JSON 缓存写入/读取/删除
        await client.set_json(cache_key, {"ok": True, "version": 1}, ttl_seconds=30)
        assert await client.get_json(cache_key) == {"ok": True, "version": 1}
        assert await client.delete(cache_key) == 1
        assert await client.get_json(cache_key) is None
    finally:
        await client.delete_prefix(client.key("infra-test:"))
        await client.close()


async def test_redis_rejects_wrong_password(settings: Settings) -> None:
    bad = clone_settings(settings, redis_password=WRONG_REDIS_PASSWORD)
    client = RedisClient(bad)
    try:
        with pytest.raises(
            (redis.exceptions.AuthenticationError, redis.exceptions.ResponseError)
        ):
            await client.ping()
    finally:
        await client.close()


async def test_redis_special_character_password_authenticates(
    settings: Settings,
) -> None:
    """真实 Redis 上验证含 @ : / ? # % + = 的密码：连接、读写、错误密码与 Celery URL。"""
    username = f"opspilot-special-{uuid.uuid4().hex[:8]}"
    admin = redis.Redis.from_url(settings.redis_connection_url, decode_responses=True)
    created = False
    try:
        try:
            admin.execute_command(
                "ACL",
                "SETUSER",
                username,
                "on",
                f">{SPECIAL_REDIS_PASSWORD}",
                "~*",
                "&*",
                "+@all",
            )
            created = True
        except redis.exceptions.ResponseError as exc:
            pytest.skip(f"当前 Redis 账号不能创建隔离 ACL 用户：{type(exc).__name__}")

        special = clone_settings(
            settings,
            redis_username=username,
            redis_password=SPECIAL_REDIS_PASSWORD,
        )
        url = special.redis_connection_url
        assert quote(SPECIAL_REDIS_PASSWORD, safe="") in url
        assert SPECIAL_REDIS_PASSWORD not in url

        client = RedisClient(special)
        cache_key = client.key("infra-special", uuid.uuid4().hex)
        try:
            assert await client.ping() is True
            await client.set_json(cache_key, {"ok": True}, ttl_seconds=30)
            assert await client.get_json(cache_key) == {"ok": True}
            assert await client.delete(cache_key) == 1
        finally:
            await client.delete_prefix(client.key("infra-special:"))
            await client.close()

        wrong_client = RedisClient(
            clone_settings(
                settings,
                redis_username=username,
                redis_password=WRONG_REDIS_PASSWORD,
            )
        )
        try:
            with pytest.raises(redis.exceptions.AuthenticationError):
                await wrong_client.ping()
        finally:
            await wrong_client.close()

        # Celery broker/backend 必须使用同一个编码后的认证 URL
        app = build_celery_app(special)
        try:
            assert app.conf.broker_url == url
            assert app.conf.result_backend == url
        finally:
            app.close()
    finally:
        if created:
            admin.execute_command("ACL", "DELUSER", username)
        admin.close()


# ------------------------------ Celery ------------------------------


def test_celery_broker_and_backend_use_authenticated_redis(settings: Settings) -> None:
    app = build_celery_app(settings)
    task_id = uuid.uuid4().hex

    connection = app.connection_for_write()
    try:
        connection.ensure_connection(max_retries=0, timeout=5)
        assert connection.connected
    finally:
        connection.release()

    try:
        app.backend.store_result(task_id, {"value": 1}, "SUCCESS")
        meta = app.backend.get_task_meta(task_id)
        assert meta["status"] == "SUCCESS"
        assert meta["result"] == {"value": 1}
    finally:
        app.backend.forget(task_id)
        app.close()


def test_celery_rejects_wrong_redis_password(settings: Settings) -> None:
    bad = clone_settings(settings, redis_password=WRONG_REDIS_PASSWORD)
    app = build_celery_app(bad)
    task_id = uuid.uuid4().hex
    connection = app.connection_for_write()
    try:
        with pytest.raises((KombuOperationalError, redis.exceptions.RedisError)):
            connection.ensure_connection(max_retries=0, timeout=5)
    finally:
        connection.release()
    try:
        with pytest.raises((KombuOperationalError, redis.exceptions.RedisError)):
            app.backend.store_result(task_id, {"value": 1}, "SUCCESS")
    finally:
        app.close()


# ------------------------------ PostgreSQL ------------------------------


async def test_postgres_special_character_password_connects(
    settings: Settings, db_dsn: str
) -> None:
    role = f"opspilot_pw_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_dsn)
    try:
        await admin.execute(
            f'CREATE ROLE "{role}" LOGIN PASSWORD \'{SPECIAL_PASSWORD}\''
        )
        await admin.execute(
            f'GRANT CONNECT ON DATABASE "{settings.postgres_db}" TO "{role}"'
        )
    finally:
        await admin.close()

    try:
        special = clone_settings(
            settings,
            postgres_user=role,
            postgres_password=SPECIAL_PASSWORD,
        )

        # SQLAlchemy + asyncpg 连接池
        database = Database(special)
        try:
            assert await database.ping() is True
        finally:
            await database.dispose()

        # 裸 asyncpg 使用 psycopg 风格 URI
        conn = await asyncpg.connect(special.psycopg_database_url)
        try:
            assert await conn.fetchval("SELECT current_user") == role
        finally:
            await conn.close()

        # psycopg（LangGraph checkpointer 使用的驱动）同一 DSN
        async with await psycopg.AsyncConnection.connect(
            special.psycopg_database_url
        ) as connection:
            cursor = await connection.execute("SELECT 1")
            assert await cursor.fetchone() == (1,)
    finally:
        admin = await asyncpg.connect(db_dsn)
        try:
            await admin.execute(
                f'REVOKE ALL PRIVILEGES ON DATABASE "{settings.postgres_db}" '
                f'FROM "{role}"'
            )
            await admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        finally:
            await admin.close()


# ------------------------------ /readyz ------------------------------


def test_readyz_reports_ok_with_authenticated_dependencies(settings: Settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"postgres": "ok", "redis": "ok"},
    }


@pytest.mark.parametrize("component", ["postgres", "redis"])
def test_readyz_reports_degraded_without_leaking_credentials(
    settings: Settings, component: str
) -> None:
    if component == "postgres":
        bad = clone_settings(settings, postgres_password=WRONG_POSTGRES_PASSWORD)
    else:
        bad = clone_settings(settings, redis_password=WRONG_REDIS_PASSWORD)
    app = create_app(bad)
    with TestClient(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"][component] != "ok"

    secrets: tuple[str, ...] = (
        WRONG_REDIS_PASSWORD,
        WRONG_POSTGRES_PASSWORD,
        settings.redis_password.get_secret_value(),
        settings.postgres_password.get_secret_value(),
        settings.admin_token.get_secret_value(),
        settings.mcp_service_token.get_secret_value(),
        settings.mcp_user_token_secret.get_secret_value(),
        settings.sqlalchemy_database_url,
        settings.redis_connection_url,
    )
    response_text = response.text
    for secret in secrets:
        assert secret not in response_text
