"""seed_demo CLI 在 docker 模式下的真实进程拒绝测试。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from conftest import TEST_REDIS_URL as DEFAULT_TEST_REDIS_URL

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT_ROOT / "scripts" / "seed_demo.py"


async def _user_count(dsn: str) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        value = await conn.fetchval("SELECT count(*) FROM users")
        return int(value or 0)
    finally:
        await conn.close()


def test_seed_demo_rejects_docker_before_database_write(
    settings: Any, db_dsn: str
) -> None:
    before = asyncio.run(_user_count(db_dsn))
    env = {
        **os.environ,
        "APP_ENV": "docker",
        "AUTH_MODE": "oidc_jwt",
        "DEMO_ADMIN_ENABLED": "true",
        "OIDC_ISSUER": "https://idp.example.com/",
        "OIDC_AUDIENCE": "opspilot-api",
        "OIDC_JWKS_URL": "https://idp.example.com/.well-known/jwks.json",
        "DATABASE_URL": settings.sqlalchemy_database_url,
        "REDIS_URL": os.environ.get("TEST_REDIS_URL", DEFAULT_TEST_REDIS_URL),
    }
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )

    assert result.returncode != 0
    assert "DEMO_ADMIN_ENABLED" in result.stderr
    assert settings.admin_token.get_secret_value() not in result.stdout
    assert settings.admin_token.get_secret_value() not in result.stderr
    assert asyncio.run(_user_count(db_dsn)) == before
