from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import AppEnv, LLMMode, Settings, get_settings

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
