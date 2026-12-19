"""OPS-003 迁移落库校验：users.external_subject 的列、唯一性与主体映射。

迁移由 `tests/conftest.py::database_url` 在测试库上执行 `alembic upgrade head`；
这里验证真实 schema、唯一约束行为与仓储映射（不按 username/email 回退）。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.models.users import User
from app.db.repositories.users import UserRepository
from app.db.session import Database
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB = 1, 2


@pytest.fixture
async def database(settings: Settings, clean_db: None) -> Database:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
    try:
        yield db
    finally:
        await db.dispose()


async def test_external_subject_column_is_nullable_and_unique(database: Database) -> None:
    async with database.session() as session:
        row = (
            await session.execute(
                text(
                    "select is_nullable, character_maximum_length "
                    "from information_schema.columns "
                    "where table_name = 'users' and column_name = 'external_subject'"
                )
            )
        ).one_or_none()
        assert row is not None
        assert row[0] == "YES"
        assert row[1] == 255

        index = (
            await session.execute(
                text(
                    "select indexdef from pg_indexes "
                    "where tablename = 'users' and indexname = 'uq_users_external_subject'"
                )
            )
        ).scalar_one_or_none()
        assert index is not None
        assert "UNIQUE" in index.upper()


async def test_repository_maps_subject_without_falling_back(database: Database) -> None:
    async with database.session() as session:
        await session.execute(
            text("update users set external_subject = :s where id = :i"),
            {"s": "idp-alice", "i": ALICE},
        )

    async with database.session() as session:
        repository = UserRepository(session)
        mapped = await repository.get_by_external_subject("idp-alice")
        assert mapped is not None and mapped.id == ALICE

        # 不按 username/email 回退匹配
        assert await repository.get_by_external_subject("alice") is None
        assert await repository.get_by_external_subject("alice@example.com") is None
        assert await repository.get_by_external_subject("idp-unknown") is None


async def test_external_subject_is_unique_but_allows_many_nulls(
    database: Database,
) -> None:
    async with database.session() as session:
        await session.execute(
            text("update users set external_subject = :s where id = :i"),
            {"s": "idp-alice", "i": ALICE},
        )

    # 重复 subject 必须被唯一索引拒绝
    with pytest.raises(IntegrityError):
        async with database.session() as session:
            await session.execute(
                text("update users set external_subject = :s where id = :i"),
                {"s": "idp-alice", "i": BOB},
            )

    # 其余用户仍可保持 NULL（唯一索引允许多个 NULL）
    async with database.session() as session:
        nulls = (
            await session.execute(
                text("select count(*) from users where external_subject is null")
            )
        ).scalar_one()
        assert nulls >= 1

        alice = await session.get(User, ALICE)
        assert alice is not None and alice.external_subject == "idp-alice"
