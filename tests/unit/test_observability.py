"""Langfuse 观测接入单测：无 key 降级、SDK 异常降级、trace 元数据。"""

from __future__ import annotations

from typing import Any

import langfuse
import pytest

from app.core.config import Settings
from app.observability.tracing import build_observation, trace_metadata


def make_settings(**overrides: Any) -> Settings:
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


def test_disabled_without_keys() -> None:
    observation = build_observation(make_settings())
    assert observation.enabled is False
    assert observation.callbacks == []
    observation.flush()  # 空实现，不应抛错


def test_disabled_when_sdk_init_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> None:
        raise RuntimeError("langfuse unavailable")

    monkeypatch.setattr(langfuse, "get_client", _boom)
    observation = build_observation(
        make_settings(langfuse_public_key="pk-lf-x", langfuse_secret_key="sk-lf-x")
    )
    assert observation.enabled is False
    assert observation.callbacks == []


def test_trace_metadata_contains_task_and_tags() -> None:
    metadata = trace_metadata(task_id="9b6cc38f-1766-4034-8ba8-222e9c735f1c", user_id=2, project_id=1)
    assert metadata["task_id"] == "9b6cc38f-1766-4034-8ba8-222e9c735f1c"
    assert metadata["user_id"] == 2
    assert metadata["project_id"] == 1
    assert "opspilot" in metadata["langfuse_tags"]
    assert metadata["langfuse_session_id"] == metadata["task_id"]
