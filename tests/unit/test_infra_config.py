"""OPS-002 配置辅助单测：.env 生成器、Celery 认证 URL 与 psycopg DSN 转换。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from conftest import (
    TEST_ADMIN_TOKEN,
    TEST_MCP_SERVICE_TOKEN,
    TEST_MCP_USER_TOKEN_SECRET,
    TEST_POSTGRES_PASSWORD,
)
from psycopg.conninfo import conninfo_to_dict

from app.core.config import Settings
from app.db.checkpoint import psycopg_dsn
from app.worker.celery_app import build_celery_app
from scripts.generate_env import (
    DEFAULT_TEMPLATE,
    generate_env_file,
    generated_values,
    main,
    render_env,
)


@pytest.fixture(autouse=True)
def _clean_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉测试进程注入的连接/凭证环境变量，保证只验证显式入参。"""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "auth_mode": "dev_header",
        "admin_token": TEST_ADMIN_TOKEN,
        "mcp_service_token": TEST_MCP_SERVICE_TOKEN,
        "mcp_user_token_secret": TEST_MCP_USER_TOKEN_SECRET,
        "postgres_password": TEST_POSTGRES_PASSWORD,
        "redis_password": "Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya",
    }
    base.update(overrides)
    return Settings(**base)


def test_psycopg_dsn_conversion_round_trips_special_characters() -> None:
    password = "P9@ss:w/rd?%#&+=Xk4Vm2Zq7Nb5Hj1Lc8"
    settings = _settings(postgres_password=password)
    dsn = psycopg_dsn(settings.sqlalchemy_database_url)

    assert dsn.startswith("postgresql://")
    assert quote(password, safe="") in dsn
    assert password not in dsn
    info = conninfo_to_dict(dsn)
    assert info["password"] == password
    assert info["user"] == "opspilot"
    assert info["dbname"] == "opspilot"
    assert settings.psycopg_database_url == dsn


def test_psycopg_dsn_requires_asyncpg_sqlalchemy_url() -> None:
    with pytest.raises(ValueError, match="asyncpg"):
        psycopg_dsn("postgresql://opspilot:Strong-Password-2026@127.0.0.1/db")


def test_celery_broker_and_backend_use_authenticated_redis_url() -> None:
    password = "Rk8@Vm3:/Xq?7#Zp%2+Nc6=Bt1Hs9Jd4Lf0Wy"
    settings = _settings(redis_password=password)
    app = build_celery_app(settings)

    expected = settings.redis_connection_url
    assert app.conf.broker_url == expected
    assert app.conf.result_backend == expected
    assert quote(password, safe="") in expected
    assert password not in expected


# ------------------------------ .env 生成器 ------------------------------


def test_generated_values_are_strong_and_unique() -> None:
    first = generated_values()
    second = generated_values()
    assert set(first) == {
        "ADMIN_TOKEN",
        "MCP_SERVICE_TOKEN",
        "MCP_USER_TOKEN_SECRET",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
        "MINIO_ROOT_PASSWORD",
        "MINIO_ROOT_USER",
    }
    for key in (
        "ADMIN_TOKEN",
        "MCP_SERVICE_TOKEN",
        "MCP_USER_TOKEN_SECRET",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
        "MINIO_ROOT_PASSWORD",
    ):
        assert len(first[key]) >= 32
        assert first[key] != second[key]
    assert first["MINIO_ROOT_USER"].startswith("opspilot-minio-")


def test_render_env_replaces_placeholders() -> None:
    template = "# comment\nADMIN_TOKEN=\nPOSTGRES_PASSWORD=\nOTHER=keep\n"
    values = {
        "ADMIN_TOKEN": "Zq7Rm2Xv9Kp4Lw8Nc3Vb6Ht1Js5Gd0Fy",
        "POSTGRES_PASSWORD": "Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya",
    }
    rendered = render_env(template, values)
    assert f"ADMIN_TOKEN={values['ADMIN_TOKEN']}" in rendered
    assert f"POSTGRES_PASSWORD={values['POSTGRES_PASSWORD']}" in rendered
    assert "OTHER=keep" in rendered
    assert "# comment" in rendered


def test_render_env_rejects_template_missing_placeholder() -> None:
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        render_env("ADMIN_TOKEN=\n", {"ADMIN_TOKEN": "x", "POSTGRES_PASSWORD": "y"})


def test_generate_env_file_refuses_to_overwrite_existing_file(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    target.write_text("DO_NOT_OVERWRITE=1\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        generate_env_file(target)
    assert target.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE=1\n"


def test_generate_env_file_writes_strong_secrets_without_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".env"
    code = main(["--output", str(target), "--template", str(DEFAULT_TEMPLATE)])
    captured = capsys.readouterr()

    assert code == 0
    assert "已生成" in captured.out
    content = target.read_text(encoding="utf-8")
    secrets = {}
    for line in content.splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            secrets[key] = value
    for key in (
        "ADMIN_TOKEN",
        "MCP_SERVICE_TOKEN",
        "MCP_USER_TOKEN_SECRET",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
        "MINIO_ROOT_PASSWORD",
    ):
        assert len(secrets[key]) >= 32
        # 生成的密钥不得出现在 stdout/stderr（脚本只打印路径）
        assert secrets[key] not in captured.out
        assert secrets[key] not in captured.err
    # 非秘密开关原样保留，供本地原生开发启用模拟管理接口
    assert secrets["DEMO_ADMIN_ENABLED"] == "true"
    # 用同一套配置校验真实读取生成的 .env（先清掉测试进程注入的环境变量）
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    settings = Settings(_env_file=target)
    assert settings.admin_token.get_secret_value() == secrets["ADMIN_TOKEN"]
    assert settings.postgres_password.get_secret_value() == secrets["POSTGRES_PASSWORD"]
    assert settings.redis_password.get_secret_value() == secrets["REDIS_PASSWORD"]
    assert settings.demo_admin_enabled is True


def test_generate_env_cli_refuses_overwrite_via_subprocess(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    target.write_text("DO_NOT_OVERWRITE=1\n", encoding="utf-8")
    import subprocess

    child_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[2] / "scripts" / "generate_env.py"),
            "--output",
            str(target),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=child_env,
    )
    # 子进程的 stdout/stderr 均不包含既有文件内容与任何密钥
    assert result.returncode != 0
    assert "拒绝覆盖" in result.stderr
    assert "DO_NOT_OVERWRITE" not in result.stdout + result.stderr
    assert target.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE=1\n"


def test_generate_env_file_creates_missing_parent_directory(tmp_path: Path) -> None:
    target = tmp_path / "nested" / ".env"
    path = generate_env_file(target)
    assert path == target
    assert target.exists()
    assert target.read_text(encoding="utf-8").startswith("#")
