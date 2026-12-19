"""`users.external_subject` 迁移的升级/降级契约单测（不连数据库）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "e3b8c1f4a2d7_add_user_external_subject.py"
)


def load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("migration_external_subject", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def add_column(self, table: str, column: Any) -> None:
        self.calls.append(
            ("add_column", (table, column.name, column.nullable, str(column.type)), {})
        )

    def create_index(
        self, name: str, table: str, columns: list[str], *, unique: bool = False
    ) -> None:
        self.calls.append(("create_index", (name, table, tuple(columns)), {"unique": unique}))

    def drop_index(self, name: str, *, table_name: str) -> None:
        self.calls.append(("drop_index", (name,), {"table_name": table_name}))

    def drop_column(self, table: str, name: str) -> None:
        self.calls.append(("drop_column", (table, name), {}))


def test_revision_is_chained_to_previous_head() -> None:
    module = load_migration()
    assert module.revision == "e3b8c1f4a2d7"
    assert module.down_revision == "d1e5f7a9c2b4"


def test_upgrade_adds_nullable_unique_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_migration()
    fake = FakeOp()
    monkeypatch.setattr(module, "op", fake)

    module.upgrade()

    assert fake.calls[0][0] == "add_column"
    _, args, _ = fake.calls[0]
    table, column, nullable, type_name = args
    assert table == "users"
    assert column == "external_subject"
    assert nullable is True  # 开发态用户不绑定 subject
    assert "VARCHAR(255)" in type_name

    assert fake.calls[1][0] == "create_index"
    _, index_args, index_kwargs = fake.calls[1]
    assert index_args == ("uq_users_external_subject", "users", ("external_subject",))
    assert index_kwargs["unique"] is True


def test_downgrade_drops_index_then_column(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_migration()
    fake = FakeOp()
    monkeypatch.setattr(module, "op", fake)

    module.downgrade()

    assert [call[0] for call in fake.calls] == ["drop_index", "drop_column"]
    assert fake.calls[0][1] == ("uq_users_external_subject",)
    assert fake.calls[0][2] == {"table_name": "users"}
    assert fake.calls[1][1] == ("users", "external_subject")
