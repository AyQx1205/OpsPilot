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


def test_canonical_field_sets_are_fixed_and_include_optionals() -> None:
    """三类 payload 的规范字段集合固定，可选字段显式存在（含 None）。"""
    resource = validate_payload("resource", {"cpu": 4, "memory_gb": 8})
    assert set(resource) == {
        "resource_type",
        "cpu",
        "memory_gb",
        "disk_gb",
        "count",
        "env",
        "zone",
    }
    assert resource["zone"] is None

    permission = validate_payload(
        "permission", {"target_user": "carol", "codes": ["deploy.trigger"]}
    )
    assert set(permission) == {"target_user", "codes", "expires_at"}
    assert permission["expires_at"] is None

    deploy = validate_payload(
        "deploy",
        {"service_name": "order-service", "env": "staging", "version": "v1.4.2"},
    )
    assert set(deploy) == {"service_name", "env", "version", "rollback_version"}
    assert deploy["rollback_version"] is None


@pytest.mark.parametrize(
    ("zone", "env"),
    [("stg-1", "staging"), ("stg-2", "staging"), ("prd-1", "prod"), ("stg-123", "staging")],
)
def test_resource_zone_accepts_canonical_values(zone: str, env: str) -> None:
    assert validate_payload(
        "resource", {"cpu": 1, "memory_gb": 1, "zone": zone, "env": env}
    )[
        "zone"
    ] == zone


@pytest.mark.parametrize("zone", ["", "stg", "stg-", "zone-1", "stg_1", "stg-1234", "STG-1"])
def test_resource_zone_rejects_invalid_values(zone: str) -> None:
    with pytest.raises(ValidationError):
        validate_payload("resource", {"cpu": 1, "memory_gb": 1, "zone": zone})


@pytest.mark.parametrize(
    ("env", "zone"),
    [("staging", "prd-1"), ("prod", "stg-1")],
)
def test_resource_zone_must_match_env(env: str, zone: str) -> None:
    with pytest.raises(ValidationError, match="zone"):
        validate_payload("resource", {"cpu": 1, "memory_gb": 1, "env": env, "zone": zone})


def test_deploy_rollback_version_semantics() -> None:
    approved = validate_payload(
        "deploy",
        {
            "service_name": "order-service",
            "env": "prod",
            "version": "v1.4.2",
            "rollback_version": "v1.4.1",
        },
    )
    assert approved["rollback_version"] == "v1.4.1"

    staging = validate_payload(
        "deploy",
        {"service_name": "order-service", "env": "staging", "version": "v1.4.2"},
    )
    assert staging["rollback_version"] is None

    for bad in ("1.4.1", "v1.4", "v1.4.2-rc1", ""):
        with pytest.raises(ValidationError):
            validate_payload(
                "deploy",
                {
                    "service_name": "order-service",
                    "env": "prod",
                    "version": "v1.4.2",
                    "rollback_version": bad,
                },
            )
