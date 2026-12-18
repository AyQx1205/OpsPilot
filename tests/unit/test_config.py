"""配置中心与凭证强校验单测。

覆盖：五类凭证缺失/弱值/历史默认值矩阵、强值成功、特殊字符 URL 构造、
SecretStr 脱敏、MCP_SERVICE_TOKEN 必需、显式 URL 兼容，以及 docker 环境的
显式裸头身份开关要求。所有用例都不读取工作区 .env。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import make_url

from app.api.deps import get_principal
from app.core.config import (
    AppEnv,
    LLMMode,
    Settings,
    get_settings,
    validate_secret,
)
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.security import ensure_admin_token, parse_principal

STRONG_APP_CREDENTIALS: dict[str, Any] = {
    "admin_token": "Admin-Token-Strong-Value-2026",
    "mcp_service_token": "MCP-Service-Token-Strong-2026",
    "mcp_user_token_secret": "MCP-User-Token-Secret-Strong-2026",
}

STRONG_COMPONENTS: dict[str, Any] = {
    "postgres_host": "127.0.0.1",
    "postgres_port": 5432,
    "postgres_user": "opspilot",
    "postgres_password": "Postgres-Password-Strong-2026",
    "postgres_db": "opspilot",
    "redis_host": "127.0.0.1",
    "redis_port": 6379,
    "redis_db": 0,
    "redis_password": "Redis-Password-Strong-2026",
}

# (环境变量名, Settings 字段名)，用于五类凭证的缺失/弱值矩阵
CREDENTIAL_FIELDS: tuple[tuple[str, str], ...] = (
    ("ADMIN_TOKEN", "admin_token"),
    ("MCP_SERVICE_TOKEN", "mcp_service_token"),
    ("MCP_USER_TOKEN_SECRET", "mcp_user_token_secret"),
    ("POSTGRES_PASSWORD", "postgres_password"),
    ("REDIS_PASSWORD", "redis_password"),
)

WEAK_VALUES: tuple[str, ...] = (
    "",
    "   ",
    "short",
    "dev-admin-token",
    "dev-mcp-token",
    "dev-mcp-user-secret",
    "opspilot",
    "minioadmin",
    "password",
    "1234567890123456",
    "aaaaaaaaaaaaaaaa",
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NO_ENV_DIRECTORY = PROJECT_ROOT / "docker"  # 该目录下没有 .env，避免测试读到工作区配置


def build_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        **STRONG_APP_CREDENTIALS,
        **STRONG_COMPONENTS,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _clean_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉进程环境里与本配置相关的变量，保证每个用例只验证显式入参。"""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ------------------------------ 基础配置 ------------------------------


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
    # 五类凭证的声明默认值为空，不存在可用的弱默认值
    for field_name in (
        "admin_token",
        "mcp_service_token",
        "mcp_user_token_secret",
        "postgres_password",
        "redis_password",
    ):
        default = Settings.model_fields[field_name].default
        assert isinstance(default, SecretStr)
        assert default.get_secret_value() == ""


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
        build_settings(langfuse_public_key="pk", langfuse_secret_key="sk").langfuse_enabled
        is True
    )


# ------------------------------ 五类凭证矩阵 ------------------------------


@pytest.mark.parametrize(("env_name", "field_name"), CREDENTIAL_FIELDS)
def test_each_credential_is_required(env_name: str, field_name: str) -> None:
    base: dict[str, Any] = {
        "_env_file": None,
        **STRONG_APP_CREDENTIALS,
        **STRONG_COMPONENTS,
    }
    base.pop(field_name)
    with pytest.raises(ValidationError, match=env_name):
        Settings(**base)


@pytest.mark.parametrize(("env_name", "field_name"), CREDENTIAL_FIELDS)
@pytest.mark.parametrize("weak_value", WEAK_VALUES)
def test_each_credential_rejects_weak_or_historical_values(
    env_name: str, field_name: str, weak_value: str
) -> None:
    with pytest.raises(ValidationError, match=env_name):
        build_settings(**{field_name: weak_value})


def test_strong_credentials_are_accepted() -> None:
    settings = build_settings()

    assert (
        settings.admin_token.get_secret_value()
        == STRONG_APP_CREDENTIALS["admin_token"]
    )
    assert (
        settings.mcp_service_token.get_secret_value()
        == STRONG_APP_CREDENTIALS["mcp_service_token"]
    )
    assert (
        settings.mcp_user_token_secret.get_secret_value()
        == STRONG_APP_CREDENTIALS["mcp_user_token_secret"]
    )
    assert (
        settings.postgres_password.get_secret_value()
        == STRONG_COMPONENTS["postgres_password"]
    )
    assert (
        settings.redis_password.get_secret_value() == STRONG_COMPONENTS["redis_password"]
    )


def test_mcp_service_token_is_required() -> None:
    with pytest.raises(ValidationError, match="MCP_SERVICE_TOKEN"):
        build_settings(mcp_service_token="")
    with pytest.raises(ValidationError, match="MCP_SERVICE_TOKEN"):
        build_settings(mcp_service_token="dev-mcp-token")


def test_validate_secret_does_not_echo_secret_value() -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_secret("ADMIN_TOKEN", "s3cret!")
    assert "ADMIN_TOKEN" in str(excinfo.value)
    assert "s3cret!" not in str(excinfo.value)


def test_missing_credentials_report_variable_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(NO_ENV_DIRECTORY)
    get_settings.cache_clear()

    with pytest.raises(RuntimeError) as excinfo:
        get_settings()

    message = str(excinfo.value)
    for env_name, _ in CREDENTIAL_FIELDS:
        assert env_name in message
    get_settings.cache_clear()


# ------------------------------ 测试环境不再注入弱令牌 ------------------------------


def test_test_env_has_no_auto_injected_tokens() -> None:
    settings = build_settings(app_env="test")
    assert settings.admin_token.get_secret_value() == STRONG_APP_CREDENTIALS["admin_token"]
    # 测试环境同样拒绝弱凭证，不做自动注入或豁免
    with pytest.raises(ValidationError, match="ADMIN_TOKEN"):
        build_settings(app_env="test", admin_token="")


# ------------------------------ URL 构造与 percent-encoding ------------------------------


def test_special_character_passwords_are_percent_encoded() -> None:
    pg_password = "P@ss:w/rd?%#&+= 2026"
    redis_password = "R@ss:w/rd?%#&+=2026"
    settings = build_settings(
        postgres_password=pg_password,
        redis_password=redis_password,
    )

    pg_url = settings.sqlalchemy_database_url
    # SQLAlchemy URL 会把 @ : / ? % # & 等字符编码；原始密码不会直接出现在 URL 里
    assert "P%40ss%3Aw%2Frd%3F%25%23%26" in pg_url
    assert pg_password not in pg_url
    assert make_url(pg_url).password == pg_password

    redis_url = settings.redis_connection_url
    assert quote(redis_password, safe="") in redis_url
    assert redis_password not in redis_url
    assert unquote(urlsplit(redis_url).password or "") == redis_password

    psycopg_dsn = settings.psycopg_database_url
    assert quote(pg_password, safe="") in psycopg_dsn
    assert pg_password not in psycopg_dsn


def test_secret_fields_are_masked_in_repr_and_str() -> None:
    settings = build_settings(
        openai_api_key="OpenAI-Key-Strong-2026",
        langfuse_secret_key="Langfuse-Secret-Strong-2026",
    )
    rendered = repr(settings) + str(settings)

    for secret in (
        STRONG_APP_CREDENTIALS["admin_token"],
        STRONG_APP_CREDENTIALS["mcp_service_token"],
        STRONG_APP_CREDENTIALS["mcp_user_token_secret"],
        STRONG_COMPONENTS["postgres_password"],
        STRONG_COMPONENTS["redis_password"],
        "OpenAI-Key-Strong-2026",
        "Langfuse-Secret-Strong-2026",
    ):
        assert secret not in rendered
    assert "SecretStr('**********')" in rendered


# ------------------------------ 显式 URL 兼容入口 ------------------------------


def test_explicit_urls_are_accepted_without_component_passwords() -> None:
    pg_password = "Explicit-Pg-Password-2026"
    redis_password = "Explicit-Redis-Password-2026"
    pg_url = (
        "postgresql+asyncpg://opspilot:"
        f"{quote(pg_password, safe='')}@db.internal:5433/opspilot"
    )
    redis_url = (
        f"redis://:{quote(redis_password, safe='')}@cache.internal:6380/0"
    )
    settings = Settings(
        _env_file=None,
        **STRONG_APP_CREDENTIALS,
        database_url=pg_url,
        redis_url=redis_url,
    )

    assert settings.sqlalchemy_database_url == pg_url
    assert settings.redis_connection_url == redis_url
    assert settings.psycopg_database_url == pg_url.replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )


def test_explicit_urls_are_validated_for_strength_and_driver() -> None:
    weak_pg = "postgresql+asyncpg://opspilot:opspilot@127.0.0.1:5432/opspilot"
    weak_redis = "redis://:opspilot@127.0.0.1:6379/0"
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        build_settings(database_url=weak_pg)
    with pytest.raises(ValidationError, match="REDIS_URL"):
        build_settings(redis_url=weak_redis)
    with pytest.raises(ValidationError, match="asyncpg"):
        build_settings(
            database_url="postgresql://opspilot:Strong-Password-2026@127.0.0.1/opspilot"
        )
    with pytest.raises(ValidationError, match="redis"):
        build_settings(redis_url="http://:Strong-Password-2026@127.0.0.1:6379/0")


# ------------------------------ 安全开关与身份解析 ------------------------------


def test_admin_token_has_no_usable_default() -> None:
    with pytest.raises(ForbiddenError):
        ensure_admin_token("dev-admin-token", "")


def test_admin_token_requires_exact_match() -> None:
    ensure_admin_token("s3cret", "s3cret")

    with pytest.raises(ForbiddenError):
        ensure_admin_token("s3cret ", "s3cret")
    with pytest.raises(ForbiddenError):
        ensure_admin_token(None, "s3cret")


def test_docker_requires_explicit_header_auth_flag() -> None:
    with pytest.raises(ValidationError, match="ALLOW_HEADER_AUTH"):
        build_settings(app_env="docker")


def test_docker_rejects_weak_credentials_like_every_other_env() -> None:
    with pytest.raises(ValidationError, match="ADMIN_TOKEN"):
        build_settings(
            app_env="docker", admin_token="dev-admin-token", allow_header_auth=False
        )
    with pytest.raises(ValidationError, match="MCP_USER_TOKEN_SECRET"):
        build_settings(
            app_env="docker",
            mcp_user_token_secret="dev-mcp-user-secret",
            allow_header_auth=False,
        )


def test_docker_can_explicitly_opt_in_to_header_auth() -> None:
    settings = build_settings(
        app_env="docker",
        allow_header_auth=True,
    )

    assert settings.allow_header_auth is True
    assert settings.admin_token.get_secret_value() == STRONG_APP_CREDENTIALS["admin_token"]


def test_header_auth_can_be_disabled() -> None:
    with pytest.raises(UnauthorizedError):
        parse_principal("1", allow_header_auth=False)

    assert parse_principal("1").user_id == 1


def test_dependency_passes_header_auth_setting() -> None:
    """FastAPI 依赖必须把配置开关传给解析函数，而不是永远放行。"""
    with pytest.raises(UnauthorizedError):
        get_principal(build_settings(allow_header_auth=False), "1")

    assert get_principal(build_settings(), "1").user_id == 1
