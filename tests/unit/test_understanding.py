"""理解阶段纯函数单测：澄清回答的项目编码归一化。"""

from __future__ import annotations

from typing import Any

import pytest

from app.agent.nodes.understanding import (
    merge_clarification,
    merge_clarification_slots,
)


@pytest.mark.parametrize("key", ["project_code", "project.code", "code"])
def test_project_code_keys_are_normalized(key: str) -> None:
    slots = merge_clarification_slots({"project_code": "proj-a"}, {key: " proj-b "})

    assert slots["project_code"] == "proj-b"


def test_project_code_ignores_empty_values() -> None:
    assert merge_clarification_slots({}, {"project.code": ""}) == {}
    assert merge_clarification_slots({}, {"project.code": None}) == {}
    assert merge_clarification_slots({"project_code": "proj-a"}, {"code": "   "}) == {
        "project_code": "proj-a"
    }


def test_project_code_does_not_enter_draft_payload() -> None:
    drafts: list[Any] = [
        {
            "type": "resource",
            "payload": {"memory_gb": 8},
            "depends_on_index": None,
        }
    ]

    merged = merge_clarification(drafts, {"project.code": "proj-b", "cpu": 8})

    assert merged[0]["payload"]["cpu"] == 8
    assert "project_code" not in merged[0]["payload"]
    # 不修改调用方传入的草稿
    assert "cpu" not in drafts[0]["payload"]
