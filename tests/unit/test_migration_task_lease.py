"""OPS-004 迁移（租约/动作/unknown）的升级与降级契约单测（不连数据库）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "f7c2a9e4b1d8_task_lease_and_actions.py"
)


def load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("migration_task_lease", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeBind:
    def __init__(self, unknown_count: int) -> None:
        self.unknown_count = unknown_count

    def execute(self, statement: Any) -> Any:
        count = self.unknown_count

        class Result:
            def scalar_one(self) -> int:
                return count

        return Result()


class FakeOp:
    def __init__(self, *, unknown_count: int = 0) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._bind = FakeBind(unknown_count)

    def get_bind(self) -> FakeBind:
        return self._bind

    def add_column(self, table: str, column: Any) -> None:
        self.calls.append(("add_column", (table, column.name), {}))

    def create_index(self, name: str, table: str, columns: list[str], **kwargs: Any) -> None:
        self.calls.append(("create_index", (name, table), kwargs))

    def drop_index(self, name: str, *, table_name: str) -> None:
        self.calls.append(("drop_index", (name, table_name), {}))

    def drop_column(self, table: str, name: str) -> None:
        self.calls.append(("drop_column", (table, name), {}))

    def execute(self, statement: Any) -> None:
        self.calls.append(("execute", (str(statement),), {}))

    def create_check_constraint(
        self, name: str, table: str, condition: str, **kwargs: Any
    ) -> None:
        self.calls.append(("create_check_constraint", (name, table, condition), kwargs))


def test_revision_chain() -> None:
    module = load_migration()
    assert module.revision == "f7c2a9e4b1d8"
    assert module.down_revision == "e3b8c1f4a2d7"


def test_upgrade_adds_lease_action_and_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_migration()
    fake = FakeOp()
    monkeypatch.setattr(module, "op", fake)

    module.upgrade()

    columns = [call for call in fake.calls if call[0] == "add_column"]
    task_columns = {call[1][1] for call in columns if call[1][0] == "tasks"}
    assert {
        "lease_owner",
        "lease_token",
        "lease_expires_at",
        "action",
        "action_version",
        "clarify_token",
        "clarify_input",
    } <= task_columns
    assert any(
        call[1] == ("executions", "lease_token") for call in columns
    )
    # 允许 unknown 的 check constraint 与历史 queued/running 回填
    checks = [call for call in fake.calls if call[0] == "create_check_constraint"]
    assert checks and "unknown" in checks[-1][1][2]
    assert any(call[0] == "execute" for call in fake.calls)


def test_downgrade_aborts_when_unknown_rows_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_migration()
    fake = FakeOp(unknown_count=1)
    monkeypatch.setattr(module, "op", fake)

    with pytest.raises(RuntimeError, match="unknown"):
        module.downgrade()
    # 中止发生在任何结构修改之前
    assert fake.calls == []


def test_downgrade_restores_statuses_and_drops_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_migration()
    fake = FakeOp(unknown_count=0)
    monkeypatch.setattr(module, "op", fake)

    module.downgrade()

    checks = [call for call in fake.calls if call[0] == "create_check_constraint"]
    assert checks and "unknown" not in checks[-1][1][2]
    dropped = {call[1] for call in fake.calls if call[0] == "drop_column"}
    assert ("tasks", "lease_token") in dropped
    assert ("executions", "lease_token") in dropped


def test_unknown_status_is_part_of_enum() -> None:
    from app.db.models.enums import ExecutionStatus

    assert ExecutionStatus.UNKNOWN.value == "unknown"


def test_task_model_has_lease_expiry_index() -> None:
    from app.db.models.workflow import Task

    names = {index.name for index in Task.__table__.indexes}
    assert "ix_tasks_lease_expires" in names


def test_backfill_statement_targets_queued_and_running(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_migration()
    fake = FakeOp()
    monkeypatch.setattr(module, "op", fake)
    module.upgrade()
    statements = " ".join(str(call[1][0]) for call in fake.calls if call[0] == "execute")
    assert "UPDATE tasks SET action = 'run'" in statements
    assert "status IN ('queued', 'running')" in statements
