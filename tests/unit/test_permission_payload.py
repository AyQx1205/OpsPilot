"""权限申请 payload 规范化与业务指纹测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.ids import payload_hash
from app.schemas.request_payload import validate_payload


def test_codes_are_sorted_deduplicated_and_stripped() -> None:
    payload = validate_payload(
        "permission",
        {
            "target_user": "erin",
            "codes": ["deploy.trigger", " deploy.request ", "deploy.trigger"],
        },
    )

    assert payload["codes"] == ["deploy.request", "deploy.trigger"]


def test_same_permission_set_gets_same_fingerprint() -> None:
    first = validate_payload(
        "permission",
        {"target_user": "erin", "codes": ["deploy.trigger", "deploy.request"]},
    )
    second = validate_payload(
        "permission",
        {
            "target_user": "erin",
            "codes": ["deploy.request", "deploy.trigger", "deploy.request"],
        },
    )

    assert payload_hash(first) == payload_hash(second)


def test_different_permission_sets_get_different_fingerprint() -> None:
    first = validate_payload(
        "permission", {"target_user": "erin", "codes": ["deploy.request"]}
    )
    second = validate_payload(
        "permission", {"target_user": "erin", "codes": ["deploy.trigger"]}
    )

    assert payload_hash(first) != payload_hash(second)


def test_target_user_and_expiry_are_preserved() -> None:
    payload = validate_payload(
        "permission",
        {
            "target_user": "erin",
            "codes": ["deploy.request"],
            "expires_at": "2099-01-01T00:00:00+00:00",
        },
    )

    assert payload["target_user"] == "erin"
    assert payload["expires_at"].startswith("2099-01-01")


@pytest.mark.parametrize(
    "codes",
    [[], ["", "   "], [123]],
    ids=["empty", "blank", "non-string"],
)
def test_invalid_codes_are_rejected(codes: list[object]) -> None:
    with pytest.raises(ValidationError):
        validate_payload(
            "permission", {"target_user": "erin", "codes": codes}
        )
