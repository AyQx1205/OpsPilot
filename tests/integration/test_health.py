from __future__ import annotations

from typing import Annotated

import pytest
from conftest import ADMIN_TOKEN
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_principal, require_admin
from app.core.errors import ConflictError
from app.core.security import Principal


def test_healthz_is_independent_of_dependencies(client: TestClient) -> None:
    response = client.get("/healthz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "OpsPilot"
    assert body["version"] == "0.1.0"


def test_meta_exposes_runtime_modes(client: TestClient) -> None:
    response = client.get("/api/v1/meta")

    assert response.status_code == 200
    body = response.json()
    assert body["env"] == "test"
    assert body["llm_mode"] == "rule"
    assert body["embedding_mode"] == "hash"
    assert body["langfuse_enabled"] is False


@pytest.mark.integration
def test_readyz_reports_postgres_and_redis(client: TestClient) -> None:
    response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"postgres": "ok", "redis": "ok"},
    }


def test_not_found_uses_unified_envelope(client: TestClient) -> None:
    response = client.get("/api/v1/not-exists")

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["request_id"]


def test_request_id_header_is_echoed_and_written_into_error_body(client: TestClient) -> None:
    response = client.get("/api/v1/not-exists", headers={"X-Request-Id": "trace-abc"})

    assert response.headers["X-Request-Id"] == "trace-abc"
    assert response.json()["request_id"] == "trace-abc"


def test_app_error_envelope(app: FastAPI, client: TestClient) -> None:
    @app.get("/_test/conflict")
    async def _conflict() -> None:
        raise ConflictError("资源冲突", details={"resource": "vm-stg-0007"})

    response = client.get("/_test/conflict")

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "CONFLICT"
    assert body["message"] == "资源冲突"
    assert body["details"] == {"resource": "vm-stg-0007"}


def test_validation_error_envelope(app: FastAPI, client: TestClient) -> None:
    @app.get("/_test/validate")
    async def _validate(q: int) -> dict[str, int]:
        return {"q": q}

    response = client.get("/_test/validate", params={"q": "abc"})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "INVALID_ARGUMENT"
    assert body["details"]["errors"]
    assert body["details"]["errors"][0]["loc"] == "query.q"


def test_principal_requires_user_header(app: FastAPI, client: TestClient) -> None:
    @app.get("/_test/me")
    async def _me(principal: Annotated[Principal, Depends(get_principal)]) -> dict[str, int]:
        return {"user_id": principal.user_id}

    assert client.get("/_test/me").status_code == 401
    assert client.get("/_test/me", headers={"X-User-Id": "abc"}).status_code == 400

    ok = client.get("/_test/me", headers={"X-User-Id": "7"})
    assert ok.status_code == 200
    assert ok.json() == {"user_id": 7}


def test_admin_token_guard(app: FastAPI, client: TestClient) -> None:
    @app.post("/_test/admin", dependencies=[Depends(require_admin)])
    async def _admin() -> dict[str, bool]:
        return {"ok": True}

    assert client.post("/_test/admin").status_code == 403
    assert client.post("/_test/admin", headers={"X-Admin-Token": "wrong"}).status_code == 403

    ok = client.post("/_test/admin", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}
