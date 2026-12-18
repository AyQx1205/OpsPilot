"""运行时健壮性回归：DEBUG 统一异常信封、Redis 超时与 TTL=0 语义。"""

from __future__ import annotations

from typing import Any

import fakeredis.aioredis
import httpx
import pytest

from app.core import redis as redis_module
from app.core.config import Settings
from app.core.redis import RedisClient
from app.main import create_app


def build_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "auth_mode": "dev_header",
        "database_url": (
            "postgresql+asyncpg://opspilot:Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
            "@127.0.0.1:15432/db"
        ),
        "redis_url": "redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:16379/0",
        "cache_ttl_seconds": 60,
    }
    base.update(overrides)
    return Settings(**base)


async def test_debug_true_still_returns_unified_envelope() -> None:
    application = create_app(build_settings(debug=True))
    assert application.debug is False

    @application.get("/_boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/_boom")

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "INTERNAL_ERROR"
    assert "boom" not in body["message"]


async def test_redis_set_json_with_zero_ttl_does_not_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(
        redis_module.Redis, "from_url", staticmethod(lambda *args, **kwargs: fake)
    )
    client = RedisClient(build_settings())

    await client.set_json("cache:k", {"v": 1}, ttl_seconds=0)
    assert await client.get_json("cache:k") is None

    await client.set_json("cache:default", {"v": 1})
    assert await client.get_json("cache:default") == {"v": 1}
    assert await fake.ttl("cache:default") > 0
    await client.close()


def test_redis_client_sets_socket_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_from_url(url: str, **kwargs: Any) -> Any:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(redis_module.Redis, "from_url", staticmethod(fake_from_url))
    RedisClient(build_settings())

    assert captured["kwargs"]["decode_responses"] is True
    assert captured["kwargs"]["socket_connect_timeout"] == redis_module.SOCKET_CONNECT_TIMEOUT
    assert captured["kwargs"]["socket_timeout"] == redis_module.SOCKET_TIMEOUT
