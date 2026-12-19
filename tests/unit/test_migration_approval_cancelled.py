"""审批 cancelled 状态迁移的升级/降级契约单测（不连数据库）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "b3e9f1c5d7a2_approval_cancelled.py"
)


def load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("migration_approval_cancelled", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeBind:
    def __init__(self, cancelled: int) -> None:
        self.cancelled = cancelled

    def execute(self, _statement: Any) -> Any:
        count = self.cancelled

        class Result:
            def scalar_one(self) -> int:
                return count

        return Result()


class FakeOp:
    def __init__(self, *, cancelled: int = 0) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._bind = FakeBind(cancelled)

    def get_bind(self) -> FakeBind:
        return self._bind

    def execute(self, statement: Any) -> None:
        self.calls.append(("execute", (str(statement),)))

    def create_check_constraint(self, name: str, table: str, condition: str) -> None:
        self.calls.append(("check", (name, table, condition)))


def test_revision_chain() -> None:
    module = load_migration()
    assert module.revision == "b3e9f1c5d7a2"
    assert module.down_revision == "f7c2a9e4b1d8"


def test_upgrade_allows_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_migration()
    fake = FakeOp()
    monkeypatch.setattr(module, "op", fake)

    module.upgrade()

    checks = [call for call in fake.calls if call[0] == "check"]
    assert checks
    assert "cancelled" in checks[-1][1][2]


def test_downgrade_aborts_when_cancelled_rows_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_migration()
    fake = FakeOp(cancelled=1)
    monkeypatch.setattr(module, "op", fake)

    with pytest.raises(RuntimeError, match="cancelled"):
        module.downgrade()
    assert fake.calls == []


def test_downgrade_restores_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_migration()
    fake = FakeOp()
    monkeypatch.setattr(module, "op", fake)

    module.downgrade()

    checks = [call for call in fake.calls if call[0] == "check"]
    assert checks
    assert "cancelled" not in checks[-1][1][2]
