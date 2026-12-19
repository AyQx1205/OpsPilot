"""seed_demo CLI 环境保护：拒绝必须发生在创建 Database 之前。"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import AppEnv

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "seed_demo.py"


def load_script() -> Any:
    spec = importlib.util.spec_from_file_location("seed_demo_guard", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("app_env", "enabled"),
    [
        (AppEnv.DOCKER, True),
        (AppEnv.LOCAL, False),
        (AppEnv.TEST, False),
        (AppEnv.DOCKER, False),
    ],
)
def test_seed_demo_refuses_before_database(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app_env: AppEnv,
    enabled: bool,
) -> None:
    module = load_script()
    settings = SimpleNamespace(app_env=app_env, demo_admin_enabled=enabled)
    monkeypatch.setattr(module, "get_settings", lambda: settings)

    def _database_must_not_be_created(*_: Any, **__: Any) -> Any:
        raise AssertionError("Database 不得在环境校验之前创建")

    monkeypatch.setattr(module, "Database", _database_must_not_be_created)

    with pytest.raises(SystemExit) as excinfo:
        asyncio.run(module.main())

    assert excinfo.value.code not in (0, None)
    captured = capsys.readouterr()
    assert "DEMO_ADMIN_ENABLED" in captured.err
    assert "APP_ENV=local|test" in captured.err
