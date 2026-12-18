"""检索栈生命周期单测：进程级复用、线程构建、配置变更重建。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from app.agent import runner
from app.core.config import Settings


class FakeRetriever:
    built = 0
    thread_ids: list[int] = []
    closed = 0

    @classmethod
    def from_settings(cls, settings: Settings) -> FakeRetriever:
        cls.built += 1
        cls.thread_ids.append(threading.get_ident())
        return cls()

    def close(self) -> None:
        type(self).closed += 1


def build_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "auth_mode": "dev_header",
        "database_url": (
            "postgresql+asyncpg://opspilot:Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya"
            "@127.0.0.1:15432/db"
        ),
        "redis_url": "redis://:Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya@127.0.0.1:16379/0",
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _reset_shared(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    FakeRetriever.built = 0
    FakeRetriever.thread_ids = []
    FakeRetriever.closed = 0
    monkeypatch.setattr(runner, "HybridRetriever", FakeRetriever)
    runner.reset_shared_retriever()
    yield
    runner.reset_shared_retriever()


@pytest.mark.asyncio
async def test_shared_retriever_built_once_in_worker_thread() -> None:
    settings = build_settings()

    first, second = await asyncio.gather(
        runner.get_shared_retriever(settings),
        runner.get_shared_retriever(settings),
    )

    assert first is second
    assert FakeRetriever.built == 1
    assert FakeRetriever.thread_ids[0] != threading.get_ident()

    again = await runner.get_shared_retriever(settings)
    assert again is first
    assert FakeRetriever.built == 1


@pytest.mark.asyncio
async def test_shared_retriever_rebuilds_when_settings_change() -> None:
    first = await runner.get_shared_retriever(
        build_settings(vector_db_collection="kb_a")
    )
    second = await runner.get_shared_retriever(
        build_settings(vector_db_collection="kb_b")
    )

    assert first is not second
    assert FakeRetriever.built == 2
