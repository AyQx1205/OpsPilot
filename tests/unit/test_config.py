"""配置中心、凭证强校验与认证模式单测。

覆盖：五类凭证缺失/弱值/历史默认值矩阵、强值成功、特殊字符 URL 构造、
SecretStr 脱敏、MCP_SERVICE_TOKEN 必需、显式 URL 兼容，以及 AUTH_MODE
（oidc_jwt / dev_header）的强制显式配置与互斥规则。所有用例都不读取工作区 .env。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import make_url
from starlette.requests import Request

from app.api.deps import get_principal
from app.core.config import (
    AppEnv,
    AuthMode,
    LLMMode,
    Settings,
    get_settings,
    validate_secret,
)
from app.core.errors import BadRequestError, ForbiddenError, UnauthorizedError
from app.core.security import ensure_admin_token, parse_principal


def make_request(headers: dict[str, str]) -> Request:
    """构造最小 Starlette 请求，供依赖函数直接调用。"""
    raw_headers = [
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in headers.items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
        "query_string": b"",
    }
    return Request(scope)

STRONG_APP_CREDENTIALS: dict[str, Any] = {
    "admin_token": "Zq7Rm2Xv9Kp4Lw8Nc3Vb6Ht1Js5Gd0Fy",
    "mcp_service_token": "Xr4Km8Qp2Zv7Nc3Wb9Lt5Hs1Jd6Gf0Ya",
    "mcp_user_token_secret": "Wm6Qz2Vr9Kp4Xc8Nb3Lt7Hs1Jd5Gf0Ya",
}

STRONG_COMPONENTS: dict[str, Any] = {
    "postgres_host": "127.0.0.1",
    "postgres_port": 5432,
    "postgres_user": "opspilot",
    "postgres_password": "Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya",
    "postgres_db": "opspilot",
    "redis_host": "127.0.0.1",
    "redis_port": 6379,
    "redis_db": 0,
    "redis_password": "Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya",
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
    "password12345678",
    "abcdefghijklmnop",
    "Admin-Token-2026!",
    "Admin-Token-2026!Admin-Token-2026!",
    "dev-admin-token",
    "dev-mcp-token",
    "dev-mcp-user-secret",
    "DEV-ADMIN-TOKEN",
    "Dev-Mcp-User-Secret",
    "opspilot",
    "minioadmin",
    "password",
    "Secret-Password-2026-Secret-Password-2026",
    "1234567890123456",
    "aaaaaaaaaaaaaaaa",
    "abcabcabcabcabcabcabcabcabcabcab",
    "abcdefghijklmnopqrstuvwxyz012345",
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NO_ENV_DIRECTORY = PROJECT_ROOT / "docker"  # 该目录下没有 .env，避免测试读到工作区配置


def build_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "auth_mode": AuthMode.DEV_HEADER,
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
    assert settings.auth_mode is AuthMode.DEV_HEADER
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


# 32 位、32 种不同字符的随机值：用于长度边界
BOUNDARY_32 = "Zq7Rm2Xv9Kp4Lw8Nc3Vb6Ht1Js5Gd0Fy"
# 32 位、恰好 8 种不同字符且无连续序列/重复片段的随机值
BOUNDARY_8_UNIQUE = "aebfcgdhbdagehcfcgfbdheahecadfbg"
# 同上，但改成 7 种不同字符（把 h 换成 b）
BOUNDARY_7_UNIQUE = "aebfcgdbbdagebcfcgfbdbeabecadfbg"


@pytest.mark.parametrize(("env_name", "field_name"), CREDENTIAL_FIELDS)
def test_length_boundary_is_32_characters(env_name: str, field_name: str) -> None:
    """31 位随机值必须失败，32 位同类随机值必须通过。"""
    with pytest.raises(ValidationError, match=env_name):
        build_settings(**{field_name: BOUNDARY_32[:31]})

    settings = build_settings(**{field_name: BOUNDARY_32})
    assert getattr(settings, field_name).get_secret_value() == BOUNDARY_32


@pytest.mark.parametrize(("env_name", "field_name"), CREDENTIAL_FIELDS)
def test_unique_character_boundary_is_8(env_name: str, field_name: str) -> None:
    """7 种不同字符必须失败，8 种不同字符且长度足够必须通过。"""
    assert len(set(BOUNDARY_7_UNIQUE)) == 7
    assert len(set(BOUNDARY_8_UNIQUE)) == 8

    with pytest.raises(ValidationError, match=env_name):
        build_settings(**{field_name: BOUNDARY_7_UNIQUE})

    settings = build_settings(**{field_name: BOUNDARY_8_UNIQUE})
    assert getattr(settings, field_name).get_secret_value() == BOUNDARY_8_UNIQUE


OBVIOUS_WEAK_VALUES: tuple[str, ...] = (
    "password12345678",
    "abcdefghijklmnop",
    "Admin-Token-2026!",
    "Admin-Token-2026!Admin-Token-2026!",
    "SECRET-KEY-2026!SECRET-KEY-2026!",
    "dev-secret-2026!dev-secret-2026!",
    "abcdefghijklmnopqrstuvwxyz012345",
    "0123456789abcdefghijklmnopqrstuv",
    "qwertyuiopasdfghjklzxcvbnm12345",
    "abcdabcdabcdabcdabcdabcdabcdabcd",
)


@pytest.mark.parametrize(("env_name", "field_name"), CREDENTIAL_FIELDS)
@pytest.mark.parametrize("obvious_value", OBVIOUS_WEAK_VALUES)
def test_obvious_guessable_patterns_are_rejected(
    env_name: str, field_name: str, obvious_value: str
) -> None:
    """常见弱口令、顺序序列、重复片段与 Admin/Secret/Dev 变体一律拒绝。"""
    with pytest.raises(ValidationError, match=env_name):
        build_settings(**{field_name: obvious_value})


@pytest.mark.parametrize(("env_name", "field_name"), CREDENTIAL_FIELDS)
@pytest.mark.parametrize("bad_char", [" ", "\t", "\n", "\r", "\x00", "\x1f", "\x7f"])
def test_whitespace_and_control_characters_are_rejected(
    env_name: str, field_name: str, bad_char: str
) -> None:
    """空白、换行、控制字符出现在任意位置都必须失败（长度仍满足 32 位）。"""
    value = BOUNDARY_32[:16] + bad_char + BOUNDARY_32[16:]
    assert len(value) == 33
    with pytest.raises(ValidationError, match=env_name):
        build_settings(**{field_name: value})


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


def test_validation_error_text_reports_rule_but_not_value() -> None:
    weak_value = "password12345678"
    with pytest.raises(ValidationError) as excinfo:
        build_settings(admin_token=weak_value)
    message = str(excinfo.value)
    assert "ADMIN_TOKEN" in message
    assert weak_value not in message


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
    # 覆盖 @ : / ? # % + = 等会破坏 URI 的字符；不含空白（空白已被强校验拒绝）
    pg_password = "P9@ss:w/rd?%#&+=Xk4Vm2Zq7Nb5Hj1Lc8"
    redis_password = "Rk8@Vm3:/Xq?7#Zp%2+Nc6=Bt1Hs9Jd4Lf0Wy"
    settings = build_settings(
        postgres_password=pg_password,
        redis_password=redis_password,
    )

    pg_url = settings.sqlalchemy_database_url
    # SQLAlchemy URL 会把 @ : / ? % # & 等字符编码；原始密码不会直接出现在 URL 里
    assert "P9%40ss%3Aw%2Frd%3F%25%23%26" in pg_url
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
    pg_password = "Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
    redis_password = "Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya"
    pg_url = (
        "postgresql+asyncpg://opspilot:"
        f"{quote(pg_password, safe='')}@db.internal:5433/opspilot"
    )
    redis_url = (
        f"redis://:{quote(redis_password, safe='')}@cache.internal:6380/0"
    )
    settings = Settings(
        _env_file=None,
        auth_mode=AuthMode.DEV_HEADER,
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


# ------------------------------ 认证模式 ------------------------------


def test_auth_mode_is_required() -> None:
    with pytest.raises(ValidationError, match="AUTH_MODE"):
        build_settings(auth_mode=None)


def test_dev_header_mode_is_allowed_only_in_local_or_test() -> None:
    assert (
        build_settings(app_env="local", auth_mode="dev_header").auth_mode
        is AuthMode.DEV_HEADER
    )
    assert (
        build_settings(app_env="test", auth_mode="dev_header").auth_mode
        is AuthMode.DEV_HEADER
    )

    with pytest.raises(ValidationError, match="dev_header"):
        build_settings(app_env="docker", auth_mode="dev_header")


def test_unknown_auth_mode_rejected() -> None:
    with pytest.raises(ValidationError, match="oidc_jwt"):
        build_settings(auth_mode="jwt")


OIDC_ENV: dict[str, str] = {
    "oidc_issuer": "https://idp.example.com/",
    "oidc_audience": "opspilot-api",
    "oidc_jwks_url": "https://idp.example.com/.well-known/jwks.json",
}


def test_oidc_mode_requires_complete_configuration() -> None:
    for missing, name in (
        ("oidc_issuer", "OIDC_ISSUER"),
        ("oidc_audience", "OIDC_AUDIENCE"),
        ("oidc_jwks_url", "OIDC_JWKS_URL"),
    ):
        env = {**OIDC_ENV, missing: ""}
        with pytest.raises(ValidationError, match=name):
            build_settings(auth_mode="oidc_jwt", **env)

    settings = build_settings(auth_mode="oidc_jwt", **OIDC_ENV)
    assert settings.uses_oidc is True


def test_oidc_symmetric_or_none_algorithms_rejected() -> None:
    for algorithms in ("HS256", "RS256,HS256", "none", ""):
        with pytest.raises(ValidationError, match="OIDC_ALGORITHMS"):
            build_settings(
                auth_mode="oidc_jwt", oidc_algorithms=algorithms, **OIDC_ENV
            )

    settings = build_settings(auth_mode="oidc_jwt", **OIDC_ENV)
    assert "RS256" in settings.oidc_algorithm_list


def test_oidc_algorithm_list_is_normalized() -> None:
    settings = build_settings(
        auth_mode="oidc_jwt", oidc_algorithms=" rs256 , ES256 ,RS256,", **OIDC_ENV
    )
    assert settings.oidc_algorithm_list == ["RS256", "ES256"]


def test_docker_requires_https_oidc_endpoints() -> None:
    """生产（docker）必须使用 HTTPS 的 Issuer 与 JWKS，HTTP 直接拒绝。"""
    with pytest.raises(ValidationError, match="OIDC_JWKS_URL"):
        build_settings(
            app_env="docker",
            auth_mode="oidc_jwt",
            **{**OIDC_ENV, "oidc_jwks_url": "http://idp.example.com/jwks.json"},
        )
    with pytest.raises(ValidationError, match="OIDC_ISSUER"):
        build_settings(
            app_env="docker",
            auth_mode="oidc_jwt",
            **{**OIDC_ENV, "oidc_issuer": "http://idp.example.com/"},
        )

    settings = build_settings(app_env="docker", auth_mode="oidc_jwt", **OIDC_ENV)
    assert settings.uses_oidc is True


def test_non_docker_allows_explicit_http_oidc_endpoints() -> None:
    """local/test 允许显式使用 HTTP（本地 IdP / 测试桩）。"""
    http_env = {
        "oidc_issuer": "http://127.0.0.1:9000/",
        "oidc_audience": "opspilot-api",
        "oidc_jwks_url": "http://127.0.0.1:9000/jwks.json",
    }
    for app_env in ("local", "test"):
        settings = build_settings(app_env=app_env, auth_mode="oidc_jwt", **http_env)
        assert settings.oidc_jwks_url == http_env["oidc_jwks_url"]


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("oidc_issuer", "idp.example.com/", "OIDC_ISSUER"),
        ("oidc_issuer", "ftp://idp.example.com/", "OIDC_ISSUER"),
        ("oidc_issuer", "https://user:pass@idp.example.com/", "OIDC_ISSUER"),
        ("oidc_issuer", "https://idp.example.com/#frag", "OIDC_ISSUER"),
        ("oidc_issuer", "https://idp.example.com/?a=1", "OIDC_ISSUER"),
        ("oidc_jwks_url", "https://idp.example.com/#frag", "OIDC_JWKS_URL"),
    ],
)
def test_oidc_urls_must_be_canonical_absolute_urls(
    field: str, value: str, match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        build_settings(
            app_env="test",
            auth_mode="oidc_jwt",
            **{**OIDC_ENV, field: value},
        )


def test_docker_rejects_weak_credentials_like_every_other_env() -> None:
    with pytest.raises(ValidationError, match="ADMIN_TOKEN"):
        build_settings(app_env="docker", admin_token="dev-admin-token", **OIDC_ENV)
    with pytest.raises(ValidationError, match="MCP_USER_TOKEN_SECRET"):
        build_settings(
            app_env="docker",
            mcp_user_token_secret="dev-mcp-user-secret",
            **OIDC_ENV,
        )


# ------------------------------ Principal 解析 ------------------------------


def test_parse_principal_rejects_missing_or_invalid_header() -> None:
    with pytest.raises(UnauthorizedError):
        parse_principal(None)
    with pytest.raises(UnauthorizedError):
        parse_principal("  ")
    with pytest.raises(BadRequestError):
        parse_principal("abc")
    with pytest.raises(BadRequestError):
        parse_principal("0")

    assert parse_principal("1").user_id == 1


def test_principal_from_dev_header_request() -> None:
    settings = build_settings(auth_mode="dev_header")
    principal = asyncio.run(get_principal(settings, make_request({"X-User-Id": "7"})))
    assert principal.user_id == 7
    assert principal.auth_method == "dev_header"


def test_oidc_mode_ignores_header_identity() -> None:
    """OIDC 模式下伪造 X-User-Id 不会产生身份（缺少 Bearer 一律 401）。"""
    settings = build_settings(auth_mode="oidc_jwt", **OIDC_ENV)
    with pytest.raises(UnauthorizedError):
        asyncio.run(get_principal(settings, make_request({"X-User-Id": "1"})))


# ------------------------------ 模拟管理接口开关 ------------------------------


def test_demo_admin_defaults_to_disabled() -> None:
    assert build_settings().demo_admin_enabled is False


@pytest.mark.parametrize("app_env", [AppEnv.LOCAL, AppEnv.TEST])
def test_demo_admin_can_be_enabled_in_local_or_test(app_env: AppEnv) -> None:
    settings = build_settings(app_env=app_env, demo_admin_enabled=True)
    assert settings.demo_admin_enabled is True


def test_demo_admin_cannot_be_enabled_in_docker() -> None:
    with pytest.raises(ValidationError, match="DEMO_ADMIN_ENABLED"):
        build_settings(
            app_env=AppEnv.DOCKER,
            auth_mode="oidc_jwt",
            demo_admin_enabled=True,
            **OIDC_ENV,
        )
