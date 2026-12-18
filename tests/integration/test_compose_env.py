"""Docker Compose 环境变量解耦验证。

- 仅启动 postgres/redis 时不需要 MCP 用户令牌密钥；
- 完整应用启动时密钥为空会由应用配置校验拒绝；
- 不依赖 Docker daemon，只做 compose 配置渲染。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import AppEnv, Settings

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _compose_config(env_file: Path, *, admin_token: str | None) -> dict:
    env = os.environ.copy()
    env.pop("MCP_USER_TOKEN_SECRET", None)
    env.pop("ADMIN_TOKEN", None)
    if admin_token is not None:
        env["ADMIN_TOKEN"] = admin_token
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "config",
            "--format",
            "json",
        ],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_infra_services_do_not_require_mcp_secret(tmp_path: Path) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI 不可用")
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")

    rendered = _compose_config(env_file, admin_token=None)

    assert {"postgres", "redis"} <= set(rendered["services"])
    assert "MCP_USER_TOKEN_SECRET" not in rendered["services"]["postgres"].get(
        "environment", {}
    )
    assert "MCP_USER_TOKEN_SECRET" not in rendered["services"]["redis"].get(
        "environment", {}
    )


def test_full_app_renders_empty_secret_and_config_rejects_it(tmp_path: Path) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI 不可用")
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")

    rendered = _compose_config(env_file, admin_token="strong-admin")

    api_env = rendered["services"]["api"]["environment"]
    assert api_env["MCP_USER_TOKEN_SECRET"] == ""
    assert api_env["ADMIN_TOKEN"] == "strong-admin"

    with pytest.raises(ValidationError, match="MCP_USER_TOKEN_SECRET"):
        Settings(
            _env_file=None,
            app_env=AppEnv.DOCKER,
            admin_token="strong-admin",
            allow_header_auth=False,
            mcp_user_token_secret="",
            database_url="postgresql+asyncpg://opspilot:opspilot@postgres:5432/opspilot",
            redis_url="redis://redis:6379/0",
        )
