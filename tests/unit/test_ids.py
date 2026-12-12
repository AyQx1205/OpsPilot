from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.core.ids import (
    canonical_json,
    idempotency_key,
    new_request_no,
    new_task_id,
    payload_hash,
)

FIXED_TIME = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)


def test_request_no_format() -> None:
    assert new_request_no(FIXED_TIME, 7) == "REQ-20261212-0007"
    assert new_request_no(FIXED_TIME, 1234, prefix="CHG") == "CHG-20261212-1234"


def test_request_no_rejects_non_positive_seq() -> None:
    with pytest.raises(ValueError):
        new_request_no(FIXED_TIME, 0)


def test_payload_hash_ignores_key_order() -> None:
    first = payload_hash({"cpu": 4, "memory_gb": 8})
    second = payload_hash({"memory_gb": 8, "cpu": 4})

    assert first == second
    assert first != payload_hash({"cpu": 8, "memory_gb": 8})


def test_canonical_json_is_compact_and_sorted() -> None:
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'


def test_idempotency_key_depends_on_args() -> None:
    key = idempotency_key("task-1", 1, "create_resource_request", {"project_id": 3, "cpu": 4})

    assert key.startswith("task-1:1:create_resource_request:")
    assert key == idempotency_key(
        "task-1", 1, "create_resource_request", {"cpu": 4, "project_id": 3}
    )
    assert key != idempotency_key("task-1", 1, "create_resource_request", {"project_id": 3, "cpu": 8})


def test_task_id_is_uuid_shaped_and_unique() -> None:
    first = new_task_id()

    assert len(first) == 36
    assert first != new_task_id()
