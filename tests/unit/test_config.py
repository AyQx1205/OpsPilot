from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.api.deps import get_principal
from app.core.config import AppEnv, LLMMode, Settings, get_settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.security import ensure_admin_token, parse_principal

BASE_ENV = {
    "database_url": "postgresql+asyncpg://opspilot:opspilot@127.0.0.1:5432/opspilot",
    "redis_url": "redis://127.0.0.1:6379/0",
}


def build_settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **{**BASE_ENV, **overrides})


def test_defaults_applied() -> None:
    settings = build_settings()

    assert settings.app_env is AppEnv.LOCAL
    assert settings.llm_mode is LLMMode.RULE
    assert settings.api_prefix == "/api/v1"
    assert settings.approval_ttl_hours == 24
    assert settings.max_clarify_rounds == 2
    assert settings.langfuse_enabled is False
    assert settings.allow_header_auth is True
    assert settings.mcp_user_token_ttl_seconds == 300
    # 声明层默认值为空（运行期可能被 .env 覆盖，测试以字段默认值为准）
    assert Settings.model_fields["admin_token"].default == ""


def test_missing_required_env_reports_variable_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 切到空目录，确保不会读到仓库里的 .env
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    get_settings.cache_clear()

    with pytest.raises(RuntimeError) as excinfo:
        get_settings()

    message = str(excinfo.value)
    assert "DATABASE_URL" in message
    assert "REDIS_URL" in message
    get_settings.cache_clear()


def test_database_url_requires_asyncpg_driver() -> None:
    with pytest.raises(ValidationError, match="asyncpg"):
        build_settings(database_url="postgresql://opspilot:opspilot@127.0.0.1:5432/opspilot")


def test_invalid_app_env_rejected() -> None:
    with pytest.raises(ValidationError):
        build_settings(app_env="prod")


def test_log_level_and_prefix_normalized() -> None:
    settings = build_settings(log_level="debug", api_prefix="v2/")

    assert settings.log_level == "DEBUG"
    assert settings.api_prefix == "/v2"


def test_invalid_log_level_rejected() -> None:
    with pytest.raises(ValidationError, match="LOG_LEVEL"):
        build_settings(log_level="verbose")


def test_langfuse_enabled_only_when_both_keys_present() -> None:
    assert build_settings(langfuse_public_key="pk").langfuse_enabled is False
    assert (
        build_settings(langfuse_public_key="pk", langfuse_secret_key="sk").langfuse_enabled is True
    )


def test_admin_token_has_no_usable_default() -> None:
    assert Settings.model_fields["admin_token"].default == ""
    with pytest.raises(ForbiddenError):
        ensure_admin_token("dev-admin-token", "")


def test_admin_token_requires_exact_match() -> None:
    ensure_admin_token("s3cret", "s3cret")

    with pytest.raises(ForbiddenError):
        ensure_admin_token("s3cret ", "s3cret")
    with pytest.raises(ForbiddenError):
        ensure_admin_token(None, "s3cret")


def test_test_env_gets_deterministic_admin_token() -> None:
    assert build_settings(app_env="test").admin_token == "dev-admin-token"


def test_docker_requires_explicit_admin_token() -> None:
    with pytest.raises(ValidationError, match="ADMIN_TOKEN"):
        build_settings(app_env="docker", allow_header_auth=False)
    with pytest.raises(ValidationError, match="ADMIN_TOKEN"):
        build_settings(
            app_env="docker", admin_token="dev-admin-token", allow_header_auth=False
        )


def test_docker_requires_explicit_header_auth_flag() -> None:
    with pytest.raises(ValidationError, match="ALLOW_HEADER_AUTH"):
        build_settings(
            app_env="docker",
            admin_token="strong-token",
            mcp_user_token_secret="strong-user-token-secret",
        )


def test_docker_requires_explicit_user_token_secret() -> None:
    with pytest.raises(ValidationError, match="MCP_USER_TOKEN_SECRET"):
        build_settings(
            app_env="docker", admin_token="strong-token", allow_header_auth=False
        )
    with pytest.raises(ValidationError, match="MCP_USER_TOKEN_SECRET"):
        build_settings(
            app_env="docker",
            admin_token="strong-token",
            allow_header_auth=False,
            mcp_user_token_secret="",
        )
    with pytest.raises(ValidationError, match="MCP_USER_TOKEN_SECRET"):
        build_settings(
            app_env="docker",
            admin_token="strong-token",
            allow_header_auth=False,
            mcp_user_token_secret="dev-mcp-user-secret",
        )


def test_docker_can_explicitly_opt_in_to_header_auth() -> None:
    settings = build_settings(
        app_env="docker",
        admin_token="strong-token",
        allow_header_auth=True,
        mcp_user_token_secret="strong-user-token-secret",
    )

    assert settings.allow_header_auth is True
    assert settings.admin_token == "strong-token"
    assert settings.mcp_user_token_secret == "strong-user-token-secret"


def test_header_auth_can_be_disabled() -> None:
    with pytest.raises(UnauthorizedError):
        parse_principal("1", allow_header_auth=False)

    assert parse_principal("1").user_id == 1


def test_dependency_passes_header_auth_setting() -> None:
    """FastAPI 依赖必须把配置开关传给解析函数，而不是永远放行。"""
    with pytest.raises(UnauthorizedError):
        get_principal(build_settings(allow_header_auth=False), "1")

    assert get_principal(build_settings(), "1").user_id == 1
