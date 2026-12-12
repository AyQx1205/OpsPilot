from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration

ALICE_ID = 1
USER_HEADERS = {"X-User-Id": str(ALICE_ID)}


def project_id_of(client: TestClient, code: str) -> int:
    response = client.get("/api/v1/projects", headers=USER_HEADERS, params={"limit": 50})
    for item in response.json()["items"]:
        if item["code"] == code:
            return int(item["id"])
    raise AssertionError(f"未找到项目 {code}")


def test_users_support_pagination(seeded_client: TestClient) -> None:
    first = seeded_client.get(
        "/api/v1/users", headers=USER_HEADERS, params={"limit": 3, "offset": 0}
    )
    body = first.json()

    assert first.status_code == 200
    assert body["total"] == 8
    assert len(body["items"]) == 3
    assert body["items"][0]["username"] == "alice"

    second = seeded_client.get(
        "/api/v1/users", headers=USER_HEADERS, params={"limit": 3, "offset": 3}
    ).json()
    assert second["items"][0]["username"] == "dave"
    assert second["offset"] == 3


def test_projects_filter_by_env(seeded_client: TestClient) -> None:
    prod = seeded_client.get(
        "/api/v1/projects", headers=USER_HEADERS, params={"env": "prod"}
    ).json()

    assert prod["total"] == 1
    assert prod["items"][0]["code"] == "proj-c"


def test_project_detail_and_not_found(seeded_client: TestClient) -> None:
    project_id = project_id_of(seeded_client, "proj-a")
    detail = seeded_client.get(f"/api/v1/projects/{project_id}", headers=USER_HEADERS)

    assert detail.status_code == 200
    assert detail.json()["code"] == "proj-a"

    missing = seeded_client.get("/api/v1/projects/9999", headers=USER_HEADERS)
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_members_are_enriched_with_username(seeded_client: TestClient) -> None:
    project_id = project_id_of(seeded_client, "proj-a")
    body = seeded_client.get(
        f"/api/v1/projects/{project_id}/members", headers=USER_HEADERS
    ).json()

    assert body["total"] == 4
    assert {item["username"] for item in body["items"]} == {"alice", "bob", "carol", "dave"}
    roles = {item["username"]: item["role"] for item in body["items"]}
    assert roles["alice"] == "owner"
    assert roles["dave"] == "viewer"


def test_quota_uses_realtime_aggregation(seeded_client: TestClient) -> None:
    project_id = project_id_of(seeded_client, "proj-a")
    items = seeded_client.get(
        f"/api/v1/projects/{project_id}/quotas", headers=USER_HEADERS
    ).json()

    vm = next(item for item in items if item["resource_type"] == "vm")
    assert vm["cpu_limit"] == 16.0
    assert vm["used_cpu"] == 8.0
    assert vm["remaining_cpu"] == 8.0
    assert vm["used_count"] == 2
    assert vm["remaining_count"] == 6


def test_resources_filter_by_status(seeded_client: TestClient) -> None:
    available = seeded_client.get(
        "/api/v1/resources", headers=USER_HEADERS, params={"status": "available", "limit": 100}
    ).json()

    assert available["total"] == 13
    assert all(item["status"] == "available" for item in available["items"])

    all_resources = seeded_client.get(
        "/api/v1/resources", headers=USER_HEADERS, params={"limit": 100}
    ).json()
    assert all_resources["total"] == 20


def test_permissions_active_only_excludes_expired(seeded_client: TestClient) -> None:
    all_grants = seeded_client.get(
        "/api/v1/permissions", headers=USER_HEADERS, params={"limit": 100}
    ).json()
    active_grants = seeded_client.get(
        "/api/v1/permissions",
        headers=USER_HEADERS,
        params={"active_only": "true", "limit": 100},
    ).json()

    assert all_grants["total"] == 5
    assert active_grants["total"] == 4
    assert all(item["status"] == "active" for item in active_grants["items"])


def test_deployments_filter_by_project(seeded_client: TestClient) -> None:
    project_id = project_id_of(seeded_client, "proj-a")
    body = seeded_client.get(
        "/api/v1/deployments", headers=USER_HEADERS, params={"project_id": project_id}
    ).json()

    assert body["total"] == 2
    order = next(item for item in body["items"] if item["service_name"] == "order-service")
    assert order["current_version"] == "v1.4.1"
    assert "v1.4.2" in order["available_versions"]


def test_catalog_requires_known_user(seeded_client: TestClient) -> None:
    anonymous = seeded_client.get("/api/v1/projects")
    unknown = seeded_client.get("/api/v1/projects", headers={"X-User-Id": "9999"})

    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == "UNAUTHORIZED"
    assert unknown.status_code == 401


def test_invalid_enum_query_returns_validation_error(seeded_client: TestClient) -> None:
    response = seeded_client.get(
        "/api/v1/resources", headers=USER_HEADERS, params={"type": "bogus"}
    )

    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_ARGUMENT"
