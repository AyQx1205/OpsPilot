"""OPS-002 Docker Compose 静态安全回归。

只做 `docker compose config` 渲染，不启动 daemon 服务、不连接任何真实依赖：
- 默认 Compose 不发布任何宿主机端口；
- dev overlay 发布的端口全部只绑定 127.0.0.1；
- 缺少基础设施密码时渲染失败；
- 没有弱默认 token/password；
- 认证健康检查不包含密码字面值（使用认证查询而非端口探测）；
- 应用服务使用组件配置而不是 DATABASE_URL / REDIS_URL；
- MinIO profile 不再有 minioadmin 弱默认，且未启用 profile 时不要求其密钥。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    TEST_ADMIN_TOKEN,
    TEST_MCP_SERVICE_TOKEN,
    TEST_MCP_USER_TOKEN_SECRET,
    TEST_POSTGRES_PASSWORD,
    TEST_REDIS_PASSWORD,
)
from pydantic import ValidationError

from app.core.config import AppEnv, AuthMode, Settings

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"
COMPOSE_FILES = ("docker-compose.yml",)
DEV_FILE = "docker-compose.dev.yml"

# 渲染测试使用的强凭证（不是任何默认值，只存在于测试进程）
STRONG_ENV: dict[str, str] = {
    "AUTH_MODE": "oidc_jwt",
    "OIDC_ISSUER": "https://idp.example.com/",
    "OIDC_AUDIENCE": "opspilot-api",
    "OIDC_JWKS_URL": "https://idp.example.com/.well-known/jwks.json",
    "ADMIN_TOKEN": "Compose-Test-Admin-Token-2026",
    "MCP_SERVICE_TOKEN": "Compose-Test-Service-Token-2026",
    "MCP_USER_TOKEN_SECRET": "Compose-Test-User-Token-Secret-2026",
    "POSTGRES_PASSWORD": "Compose-Test-Postgres-Password-2026",
    "REDIS_PASSWORD": "Compose-Test-Redis-Password-2026",
}

FIVE_CREDENTIALS: tuple[str, ...] = (
    "ADMIN_TOKEN",
    "MCP_SERVICE_TOKEN",
    "MCP_USER_TOKEN_SECRET",
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
)

FORBIDDEN_LITERALS: tuple[str, ...] = (
    "dev-admin-token",
    "dev-mcp-token",
    "dev-mcp-user-secret",
    "opspilot:opspilot",
)

# 这些弱值只能作为“拒绝规则”出现，不能作为任何默认赋值出现
FORBIDDEN_DEFAULT_PATTERNS: tuple[str, ...] = (
    r"MINIO_ROOT_PASSWORD[=:]\s*minioadmin",
    r":-minioadmin",
    r"MINIO_SECRET_ACCESS_KEY[=:]\s*minioadmin",
)


def _example_keys() -> set[str]:
    """从 .env.example 提取所有会被 compose 插值的变量名。"""
    keys: set[str] = set()
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            keys.add(stripped.split("=", 1)[0].strip())
    keys.update({"DATABASE_URL", "REDIS_URL"})
    return keys


def _clean_environment(overrides: dict[str, str]) -> dict[str, str]:
    keys = _example_keys() | set(overrides)
    env = {name: value for name, value in os.environ.items() if name not in keys}
    env.update(overrides)
    return env


def _render(
    overrides: dict[str, str],
    *,
    files: tuple[str, ...] = COMPOSE_FILES,
    profile: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI 不可用")
    command = ["docker", "compose", "--env-file", str(ENV_EXAMPLE)]
    if profile:
        command += ["--profile", profile]
    for name in files:
        command += ["-f", str(PROJECT_ROOT / name)]
    command += ["config", "--format", "json"]
    return subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env=_clean_environment(overrides),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def _rendered(overrides: dict[str, str] | None = None, **kwargs: Any) -> dict[str, Any]:
    result = _render(STRONG_ENV if overrides is None else overrides, **kwargs)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_default_compose_publishes_no_host_ports() -> None:
    rendered = _rendered()

    assert {
        "postgres",
        "redis",
        "migrate",
        "mcp-server",
        "api",
        "worker",
        "beat",
    } <= set(rendered["services"])
    for name, service in rendered["services"].items():
        assert not service.get("ports"), f"{name} 不应发布宿主机端口"


def test_dev_overlay_publishes_only_loopback_ports() -> None:
    rendered = _rendered(
        files=("docker-compose.yml", DEV_FILE),
        profile="milvus",
    )

    expected = {
        "postgres": (5432, "15432"),
        "redis": (6379, "16379"),
        "api": (8000, "8000"),
        "mcp-server": (8001, "8001"),
        "milvus": (19530, "19530"),
    }
    published_services = {
        name for name, service in rendered["services"].items() if service.get("ports")
    }
    assert published_services == set(expected)
    for name, (target, published) in expected.items():
        ports = rendered["services"][name]["ports"]
        assert len(ports) == 1
        port = ports[0]
        assert port["host_ip"] == "127.0.0.1"
        assert port["target"] == target
        assert str(port["published"]) == published


@pytest.mark.parametrize("missing_key", ["POSTGRES_PASSWORD", "REDIS_PASSWORD"])
def test_missing_infrastructure_password_fails_render(missing_key: str) -> None:
    env = dict(STRONG_ENV)
    env.pop(missing_key)

    result = _render(env)

    assert result.returncode != 0
    assert missing_key in result.stderr


def test_compose_and_env_example_have_no_weak_defaults() -> None:
    compose_texts = {
        name: (PROJECT_ROOT / name).read_text(encoding="utf-8")
        for name in ("docker-compose.yml", DEV_FILE, ".env.example")
    }
    for name, text in compose_texts.items():
        for literal in FORBIDDEN_LITERALS:
            assert literal not in text, f"{name} 仍包含弱默认值 {literal}"
        for pattern in FORBIDDEN_DEFAULT_PATTERNS:
            assert not re.search(pattern, text), f"{name} 仍把 minioadmin 作为默认值"
        assert not re.search(
            r"\$\{(?:ADMIN_TOKEN|MCP_SERVICE_TOKEN|MCP_USER_TOKEN_SECRET|"
            r"POSTGRES_PASSWORD|REDIS_PASSWORD|MINIO_ROOT_PASSWORD):-[^}]+\}",
            text,
        ), f"{name} 为凭证设置了默认值"

    example = compose_texts[".env.example"]
    for key in (*FIVE_CREDENTIALS, "MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"):
        matches = re.findall(rf"^{key}=(.*)$", example, flags=re.MULTILINE)
        assert matches, f".env.example 缺少 {key}"
        assert all(value.strip() == "" for value in matches), f".env.example 的 {key} 不是空占位"


def test_authenticated_healthchecks_do_not_contain_password_literal() -> None:
    pg_password = "Distinctive-Postgres-Password-2026-ABCD"
    redis_password = "Distinctive-Redis-Password-2026-ABCD"
    env = {
        **STRONG_ENV,
        "POSTGRES_PASSWORD": pg_password,
        "REDIS_PASSWORD": redis_password,
    }
    rendered = _rendered(env)

    pg_healthcheck = " ".join(rendered["services"]["postgres"]["healthcheck"]["test"])
    assert "psql" in pg_healthcheck
    assert "SELECT 1" in pg_healthcheck
    assert "pg_isready" not in pg_healthcheck
    assert "POSTGRES_PASSWORD" in pg_healthcheck
    assert pg_password not in pg_healthcheck

    redis_healthcheck = " ".join(rendered["services"]["redis"]["healthcheck"]["test"])
    assert "redis-cli" in redis_healthcheck
    assert "REDISCLI_AUTH" in redis_healthcheck
    assert "PONG" in redis_healthcheck
    assert "REDIS_PASSWORD" in redis_healthcheck
    assert redis_password not in redis_healthcheck


def test_app_services_use_component_configuration() -> None:
    rendered = _rendered()

    for name in ("api", "worker", "beat", "mcp-server", "migrate"):
        env = rendered["services"][name]["environment"]
        assert env["POSTGRES_HOST"] == "postgres"
        assert env["POSTGRES_PORT"] == "5432"
        assert env["REDIS_HOST"] == "redis"
        assert env["REDIS_PORT"] == "6379"
        assert env["POSTGRES_PASSWORD"] == STRONG_ENV["POSTGRES_PASSWORD"]
        assert env["REDIS_PASSWORD"] == STRONG_ENV["REDIS_PASSWORD"]
        assert "DATABASE_URL" not in env
        assert "REDIS_URL" not in env
        assert env["ADMIN_TOKEN"] == STRONG_ENV["ADMIN_TOKEN"]
        assert env["MCP_SERVICE_TOKEN"] == STRONG_ENV["MCP_SERVICE_TOKEN"]
        assert env["MCP_USER_TOKEN_SECRET"] == STRONG_ENV["MCP_USER_TOKEN_SECRET"]


def test_minio_profile_has_no_weak_defaults_and_is_optional() -> None:
    default_rendered = _rendered()
    assert "minio" not in default_rendered["services"]

    # 启用 milvus profile 且不提供 MinIO 密钥时仍可渲染（不要求在未启用时提供），
    # 但 MinIO 容器启动脚本会在缺少凭证时失败，且配置里没有 minioadmin 弱默认值。
    rendered = _rendered(profile="milvus")
    minio = rendered["services"]["minio"]
    assert minio["environment"]["MINIO_ROOT_USER"] == ""
    assert minio["environment"]["MINIO_ROOT_PASSWORD"] == ""
    command_text = " ".join(minio.get("command") or [])
    assert "MINIO_ROOT_USER" in command_text
    assert "MINIO_ROOT_PASSWORD" in command_text
    # minioadmin 只作为启动脚本里的拒绝模式出现，不能成为默认值
    assert '"MINIO_ROOT_PASSWORD": "minioadmin"' not in json.dumps(rendered)

    # 该服务不在默认 Compose 的 services 列表中，未启用 profile 不要求其密钥
    compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for pattern in FORBIDDEN_DEFAULT_PATTERNS:
        assert not re.search(pattern, compose_text)


def test_minio_credentials_propagate_to_milvus() -> None:
    """MinIO 与 Milvus 必须使用同一组用户/密码变量，且值一致。"""
    minio_user = "opspilot-minio-propagate-user"
    minio_password = "Zx8Km3Qp7Vr2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
    env = {
        **STRONG_ENV,
        "MINIO_ROOT_USER": minio_user,
        "MINIO_ROOT_PASSWORD": minio_password,
    }
    rendered = _rendered(env, profile="milvus")

    minio_env = rendered["services"]["minio"]["environment"]
    assert minio_env["MINIO_ROOT_USER"] == minio_user
    assert minio_env["MINIO_ROOT_PASSWORD"] == minio_password

    milvus_env = rendered["services"]["milvus"]["environment"]
    assert milvus_env["MINIO_ACCESS_KEY_ID"] == minio_user
    assert milvus_env["MINIO_SECRET_ACCESS_KEY"] == minio_password
    assert milvus_env["MINIO_ACCESS_KEY_ID"] == minio_env["MINIO_ROOT_USER"]
    assert milvus_env["MINIO_SECRET_ACCESS_KEY"] == minio_env["MINIO_ROOT_PASSWORD"]

    # 默认 Compose 不发布 Milvus / MinIO 端口；dev overlay 只绑定 127.0.0.1
    assert not rendered["services"]["milvus"].get("ports")
    assert not rendered["services"]["minio"].get("ports")
    dev = _rendered(env, files=("docker-compose.yml", DEV_FILE), profile="milvus")
    assert dev["services"]["milvus"]["ports"][0]["host_ip"] == "127.0.0.1"
    assert not dev["services"]["minio"].get("ports")


def test_minio_startup_rejects_missing_short_and_weak_credentials() -> None:
    """profile 启用时，MinIO 启动脚本在开始服务前校验凭证强度（静态契约）。"""
    rendered = _rendered(profile="milvus")
    command_text = "\n".join(rendered["services"]["minio"].get("command") or [])

    # 缺省即失败
    assert "are required for the milvus profile" in command_text
    # 长度下限与部署文档一致（32 位）
    assert "$${#pass}" in command_text
    assert "-lt 32" in command_text
    # 空白与常见弱模式检查
    assert "[[:space:]]" in command_text
    assert "*password*" in command_text
    assert "*admin*" in command_text
    # 失败发生在 exec minio 之前
    assert command_text.index("exit 1") < command_text.index("exec minio server")
    # 变量只从环境读取，不写死任何密码（minioadmin 仅作为拒绝模式出现）
    assert '"MINIO_ROOT_PASSWORD": "minioadmin"' not in json.dumps(rendered)


# ------------------------------ 认证环境校验 ------------------------------


def _settings_from_render(env: dict[str, Any]) -> Settings:
    """把渲染出的认证相关环境交给真实 Settings 校验。"""
    return Settings(
        _env_file=None,
        app_env=env["APP_ENV"],
        auth_mode=env.get("AUTH_MODE") or None,
        oidc_issuer=env.get("OIDC_ISSUER", ""),
        oidc_audience=env.get("OIDC_AUDIENCE", ""),
        oidc_jwks_url=env.get("OIDC_JWKS_URL", ""),
        admin_token=TEST_ADMIN_TOKEN,
        mcp_service_token=TEST_MCP_SERVICE_TOKEN,
        mcp_user_token_secret=TEST_MCP_USER_TOKEN_SECRET,
        postgres_password=TEST_POSTGRES_PASSWORD,
        redis_password=TEST_REDIS_PASSWORD,
    )


def test_base_compose_auth_env_passes_settings_validation() -> None:
    """默认 Compose 渲染出的是 docker + oidc_jwt + HTTPS OIDC，配置校验通过。"""
    env = _rendered()["services"]["api"]["environment"]
    settings = _settings_from_render(env)

    assert settings.app_env is AppEnv.DOCKER
    assert settings.auth_mode is AuthMode.OIDC_JWT
    assert settings.uses_oidc is True
    assert settings.oidc_jwks_url.startswith("https://")


def test_default_compose_keeps_demo_admin_disabled() -> None:
    rendered = _rendered()
    for name in ("migrate", "mcp-server", "api", "worker", "beat"):
        env = rendered["services"][name]["environment"]
        assert env["DEMO_ADMIN_ENABLED"] == "false", name


def test_dev_overlay_enables_demo_admin_only_for_api() -> None:
    rendered = _rendered(files=("docker-compose.yml", DEV_FILE))
    api_env = rendered["services"]["api"]["environment"]
    assert api_env["DEMO_ADMIN_ENABLED"] == "true"
    assert api_env["APP_ENV"] == "local"
    for name in ("migrate", "mcp-server", "worker", "beat"):
        env = rendered["services"][name]["environment"]
        assert env["DEMO_ADMIN_ENABLED"] == "false", name


def test_dev_overlay_auth_env_passes_settings_validation() -> None:
    """按 README 使用 dev overlay 时渲染出 local + dev_header，且不要求 OIDC 参数。"""
    env = {
        key: value
        for key, value in STRONG_ENV.items()
        if not key.startswith("OIDC_") and key != "AUTH_MODE"
    }
    rendered = _rendered(env, files=("docker-compose.yml", DEV_FILE))["services"]["api"][
        "environment"
    ]
    settings = _settings_from_render(rendered)

    assert settings.app_env is AppEnv.LOCAL
    assert settings.auth_mode is AuthMode.DEV_HEADER
    assert settings.uses_oidc is False


def test_base_compose_rejects_dev_header_and_http_oidc() -> None:
    """默认 Compose 即使被填入开发项，也会被真实配置校验拒绝。"""
    dev_header_env = _rendered({**STRONG_ENV, "AUTH_MODE": "dev_header"})["services"]["api"][
        "environment"
    ]
    with pytest.raises(ValidationError, match="dev_header"):
        _settings_from_render(dev_header_env)

    http_env = _rendered(
        {**STRONG_ENV, "OIDC_JWKS_URL": "http://idp.example.com/jwks.json"}
    )["services"]["api"]["environment"]
    with pytest.raises(ValidationError, match="OIDC_JWKS_URL"):
        _settings_from_render(http_env)


def test_long_running_services_have_restart_policies() -> None:
    rendered = _rendered()["services"]
    for name in ("postgres", "redis", "mcp-server", "api", "worker", "beat"):
        assert rendered[name].get("restart") == "unless-stopped", name
    # 迁移必须保持一次性，不能被自动重启
    assert rendered["migrate"].get("restart") == "no"


def test_healthchecks_use_the_right_probes() -> None:
    rendered = _rendered()["services"]

    def probe(name: str) -> str:
        health = rendered[name].get("healthcheck") or {}
        return "\n".join(str(item) for item in health.get("test") or [])

    assert "/readyz" in probe("api")
    assert "/healthz" in probe("mcp-server")
    assert "SELECT 1" in probe("postgres")
    assert "redis-cli" in probe("redis")
    assert "PONG" in probe("redis")
    # Worker/Beat 没有可靠的 HTTP 探针，不能继承 8000 端口检查
    assert rendered["worker"].get("healthcheck") is None
    assert rendered["beat"].get("healthcheck") is None


def test_beat_schedule_is_persisted_on_named_volume() -> None:
    rendered = _rendered()["services"]["beat"]
    command = " ".join(str(part) for part in rendered["command"])
    assert "/app/data/celerybeat-schedule" in command
    assert "/tmp/celerybeat-schedule" not in command
    assert any(
        item.get("source") == "appdata" and item.get("target") == "/app/data"
        for item in rendered["volumes"]
    )


def test_api_and_worker_have_stop_grace_periods() -> None:
    rendered = _rendered()["services"]
    assert rendered["api"].get("stop_grace_period") == "30s"
    assert rendered["worker"].get("stop_grace_period") in {"60s", "1m0s"}
