from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.request_payload import (
    missing_required_fields,
    validate_payload,
)


def test_missing_fields_for_resource() -> None:
    assert missing_required_fields("resource", {}) == ["resource.cpu", "resource.memory_gb"]
    assert missing_required_fields("resource", {"cpu": 4}) == ["resource.memory_gb"]
    assert missing_required_fields("resource", {"cpu": 4, "memory_gb": 8}) == []


def test_missing_fields_for_permission_and_deploy() -> None:
    assert missing_required_fields("permission", {}) == [
        "permission.target_user",
        "permission.codes",
    ]
    assert missing_required_fields("deploy", {"env": "staging"}) == [
        "deploy.service_name",
        "deploy.version",
    ]


def test_resource_payload_is_normalized_with_defaults() -> None:
    payload = validate_payload("resource", {"cpu": 4, "memory_gb": 8})

    assert payload["resource_type"] == "vm"
    assert payload["disk_gb"] == 100
    assert payload["count"] == 1
    assert payload["env"] == "staging"


def test_deploy_payload_rejects_bad_version() -> None:
    with pytest.raises(ValidationError):
        validate_payload("deploy", {"service_name": "order-service", "env": "staging", "version": "1.4"})


def test_payload_rejects_unknown_field() -> None:
    with pytest.raises(ValidationError):
        validate_payload("resource", {"cpu": 4, "memory_gb": 8, "gpu": 1})


def test_unknown_request_type_rejected() -> None:
    with pytest.raises(ValidationError):
        validate_payload("network", {"foo": "bar"})
