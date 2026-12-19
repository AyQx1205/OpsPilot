"""OPS-003 REST 认证与授权集成回归。

覆盖两种认证模式的互斥、JWT 校验失败矩阵、IdP 不可用、JWKS 轮换、管理员边界，
以及 Catalog / Task / Request / Approval 的项目级授权矩阵。全部走真实 HTTP、
真实数据库与真实 Redis（测试前缀），JWT 用测试生成的非对称密钥签发。
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from conftest import (
    TEST_ADMIN_TOKEN,
    TEST_MCP_SERVICE_TOKEN,
    TEST_MCP_USER_TOKEN_SECRET,
)
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import update

from app.core.config import AppEnv, AuthMode, Settings
from app.core.oidc import JwksCache, reset_verifiers
from app.core.redis import RedisClient
from app.db.models.enums import (
    ApprovalStatus,
    RequestStatus,
    RequestType,
    TaskStatus,
    UserRole,
)
from app.db.models.users import User
from app.db.models.workflow import Approval, OpRequest, Task
from app.db.session import Database
from app.main import create_app
from app.services.seed_service import seed_all

pytestmark = pytest.mark.integration

ALICE, BOB, CAROL, DAVE, GRACE = 1, 2, 3, 4, 7
PROJ_A, PROJ_B = 1, 2

ISSUER = "https://idp.example.com/"
AUDIENCE = "opspilot-api"
JWKS_URL = "https://idp.example.com/.well-known/jwks.json"
KID = "key-1"

SUBJECTS = {
    ALICE: "idp-alice",
    BOB: "idp-bob",
    CAROL: "idp-carol",
    DAVE: "idp-dave",
    GRACE: "idp-grace",
}


# ------------------------------ 测试密钥与 JWKS ------------------------------


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _public_jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    numbers = key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64(numbers.n),
        "e": _b64(numbers.e),
    }


class FakeJwks:
    def __init__(self) -> None:
        self.document: dict[str, Any] = {"keys": []}
        self.available = True
        self.calls = 0

    async def fetch(self, _cache: Any = None) -> dict[str, Any]:
        self.calls += 1
        if not self.available:
            raise RuntimeError("idp down")
        return {"keys": list(self.document["keys"])}


@pytest.fixture(scope="module")
def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def jwks(signing_key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch) -> FakeJwks:
    fake = FakeJwks()
    fake.document = {"keys": [_public_jwk(signing_key, KID)]}

    async def _fetch(cache: JwksCache) -> dict[str, Any]:
        return await fake.fetch(cache)

    monkeypatch.setattr(JwksCache, "_fetch_http", _fetch)
    reset_verifiers()
    yield fake
    reset_verifiers()


def _token(
    key: rsa.RSAPrivateKey,
    *,
    subject: str = "idp-alice",
    kid: str = KID,
    algorithm: str = "RS256",
    claims: dict[str, Any] | None = None,
    headers: dict[str, Any] | None = None,
    key_override: Any = None,
) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": subject,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": int(now.timestamp()),
        "nbf": int((now - timedelta(seconds=5)).timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    payload.update(claims or {})
    return jwt.encode(
        payload,
        key_override if key_override is not None else key,
        algorithm=algorithm,
        headers={"kid": kid, **(headers or {})},
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ------------------------------ 应用与数据 ------------------------------


def _clone(base: Settings, **overrides: Any) -> Settings:
    params: dict[str, Any] = {
        "_env_file": None,
        "app_env": AppEnv.TEST,
        "admin_token": TEST_ADMIN_TOKEN,
        "mcp_service_token": TEST_MCP_SERVICE_TOKEN,
        "mcp_user_token_secret": TEST_MCP_USER_TOKEN_SECRET,
        "postgres_host": base.postgres_host,
        "postgres_port": base.postgres_port,
        "postgres_user": base.postgres_user,
        "postgres_password": base.postgres_password.get_secret_value(),
        "postgres_db": base.postgres_db,
        "redis_host": base.redis_host,
        "redis_port": base.redis_port,
        "redis_db": base.redis_db,
        "redis_username": base.redis_username,
        "redis_password": base.redis_password.get_secret_value(),
        "database_url": "",
        "redis_url": "",
        "redis_key_prefix": base.redis_key_prefix,
        "auth_mode": AuthMode.OIDC_JWT,
        "demo_admin_enabled": True,
        "oidc_issuer": ISSUER,
        "oidc_audience": AUDIENCE,
        "oidc_jwks_url": JWKS_URL,
        "oidc_jwks_refresh_cooldown_seconds": 60,
    }
    params.update(overrides)
    return Settings(**params)


@pytest.fixture
async def database(settings: Settings, clean_db: None) -> Any:
    db = Database(settings)
    async with db.session() as session:
        await seed_all(session)
        for user_id, subject in SUBJECTS.items():
            await session.execute(
                update(User).where(User.id == user_id).values(external_subject=subject)
            )
    try:
        yield db
    finally:
        await db.dispose()


@pytest.fixture
async def redis(settings: Settings) -> Any:
    client = RedisClient(settings)
    try:
        yield client
    finally:
        await client.close()


async def make_api(settings: Settings, database: Database, redis: RedisClient) -> Any:
    application = create_app(settings)
    application.state.database = database
    application.state.redis = redis
    transport = httpx.ASGITransport(app=application)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30)


@pytest.fixture
async def oidc_settings(settings: Settings) -> Settings:
    return _clone(settings)


@pytest.fixture
async def oidc_api(
    oidc_settings: Settings, database: Database, redis: RedisClient, jwks: FakeJwks
) -> Any:
    client = await make_api(oidc_settings, database, redis)
    async with client:
        yield client


@pytest.fixture
async def dev_api(
    settings: Settings, database: Database, redis: RedisClient
) -> Any:
    client = await make_api(settings, database, redis)
    async with client:
        yield client


# ------------------------------ 认证模式 ------------------------------


async def test_oidc_mode_ignores_forged_header(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey
) -> None:
    """OIDC 模式下仅凭 X-User-Id 不产生身份；伪造头不会覆盖 Bearer 主体。"""
    anonymous = await oidc_api.get("/api/v1/projects", headers={"X-User-Id": str(BOB)})
    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == "UNAUTHORIZED"

    alice = await oidc_api.get(
        "/api/v1/projects",
        headers={**bearer(_token(signing_key, subject="idp-alice")), "X-User-Id": str(BOB)},
    )
    assert alice.status_code == 200
    # alice 是三个项目的 owner；bob 只是其中两个项目的成员
    assert alice.json()["total"] == 3


async def test_dev_header_mode_rejects_bearer_only(
    dev_api: Any, signing_key: rsa.RSAPrivateKey
) -> None:
    """dev_header 模式只认可信头，带 JWT 但没有 X-User-Id 仍是 401。"""
    response = await dev_api.get(
        "/api/v1/projects", headers=bearer(_token(signing_key))
    )
    assert response.status_code == 401

    ok = await dev_api.get("/api/v1/projects", headers={"X-User-Id": str(ALICE)})
    assert ok.status_code == 200


@pytest.mark.parametrize(
    "case",
    [
        "bad_signature",
        "expired",
        "not_yet_valid",
        "wrong_issuer",
        "wrong_audience",
        "hs256",
        "none_alg",
        "missing_kid",
        "unknown_kid",
        "missing_subject_claim",
        "invalid_nbf_type",
    ],
)
async def test_invalid_tokens_return_401(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey, case: str
) -> None:
    now = datetime.now(UTC)
    if case == "bad_signature":
        token = _token(signing_key, key_override=rsa.generate_private_key(65537, 2048))
    elif case == "expired":
        token = _token(
            signing_key, claims={"exp": int((now - timedelta(minutes=5)).timestamp())}
        )
    elif case == "not_yet_valid":
        token = _token(
            signing_key, claims={"nbf": int((now + timedelta(minutes=5)).timestamp())}
        )
    elif case == "wrong_issuer":
        token = _token(signing_key, claims={"iss": "https://evil.example.com/"})
    elif case == "wrong_audience":
        token = _token(signing_key, claims={"aud": "another-api"})
    elif case == "hs256":
        token = _token(signing_key, algorithm="HS256", key_override="shared-secret-value-2026-abcdefghijklmnop")
    elif case == "none_alg":
        token = jwt.encode(
            {
                "sub": "idp-alice",
                "iss": ISSUER,
                "aud": AUDIENCE,
                "nbf": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
            },
            key=None,
            algorithm="none",
            headers={"kid": KID},
        )
    elif case == "missing_kid":
        token = jwt.encode(
            {
                "sub": "idp-alice",
                "iss": ISSUER,
                "aud": AUDIENCE,
                "nbf": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
            },
            signing_key,
            algorithm="RS256",
        )
    elif case == "unknown_kid":
        token = _token(signing_key, kid="rotated-unknown")
    elif case == "invalid_nbf_type":
        token = _token(signing_key, claims={"nbf": "not-a-number"})
    else:
        token = jwt.encode(
            {"iss": ISSUER, "aud": AUDIENCE, "nbf": 1, "exp": 9999999999},
            signing_key,
            algorithm="RS256",
            headers={"kid": KID},
        )

    response = await oidc_api.get("/api/v1/projects", headers=bearer(token))
    assert response.status_code == 401, response.text
    assert response.json()["code"] == "UNAUTHORIZED"
    assert token not in response.text


async def test_token_without_nbf_is_accepted(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey
) -> None:
    """标准 access token 可以没有 nbf；缺失时仍应正常验签。"""
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "idp-alice",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        signing_key,
        algorithm="RS256",
        headers={"kid": KID},
    )
    response = await oidc_api.get("/api/v1/projects", headers=bearer(token))
    assert response.status_code == 200, response.text


async def test_unbound_and_inactive_subject_rejected(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey, database: Database
) -> None:
    unbound = await oidc_api.get(
        "/api/v1/projects", headers=bearer(_token(signing_key, subject="idp-unknown"))
    )
    assert unbound.status_code == 401

    async with database.session() as session:
        await session.execute(update(User).where(User.id == CAROL).values(is_active=False))
    inactive = await oidc_api.get(
        "/api/v1/projects", headers=bearer(_token(signing_key, subject="idp-carol"))
    )
    assert inactive.status_code == 401


async def test_idp_unavailable_is_503_without_header_fallback(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey, jwks: FakeJwks
) -> None:
    jwks.available = False
    response = await oidc_api.get(
        "/api/v1/projects",
        headers={**bearer(_token(signing_key)), "X-User-Id": str(ALICE)},
    )
    assert response.status_code == 503
    assert response.json()["code"] == "AUTH_UNAVAILABLE"


async def test_jwks_key_rotation_is_picked_up(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey, jwks: FakeJwks
) -> None:
    # 先用初始 key 建立缓存
    first = await oidc_api.get("/api/v1/projects", headers=bearer(_token(signing_key)))
    assert first.status_code == 200

    # IdP 轮换到新 key：未知 kid 触发一次刷新后应恢复访问
    rotated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwks.document = {"keys": [_public_jwk(rotated, "key-2")]}
    response = await oidc_api.get(
        "/api/v1/projects", headers=bearer(_token(rotated, kid="key-2"))
    )
    assert response.status_code == 200
    assert jwks.calls >= 2


# ------------------------------ 管理员边界 ------------------------------


async def test_admin_requires_x_admin_token_only(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey
) -> None:
    """JWT claims（含 admin 声明）与项目 owner 身份都不能访问管理端。"""
    admin_claims = {"role": "admin", "groups": ["admins"], "scope": "opspilot:admin"}
    token = _token(signing_key, subject="idp-alice", claims=admin_claims)

    no_token = await oidc_api.post("/api/v1/admin/seed", headers=bearer(token))
    assert no_token.status_code == 403

    forged = await oidc_api.post(
        "/api/v1/admin/seed",
        headers={**bearer(token), "X-Admin-Token": "not-the-real-token"},
    )
    assert forged.status_code == 403

    ok = await oidc_api.post(
        "/api/v1/admin/seed", headers={"X-Admin-Token": TEST_ADMIN_TOKEN}
    )
    assert ok.status_code == 200


# ------------------------------ 任务 owner / 角色 ------------------------------


async def test_task_and_children_are_owner_only(
    oidc_api: Any,
    signing_key: rsa.RSAPrivateKey,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.api.v1.tasks.enqueue_run", lambda *_args, **_kwargs: "inline")
    created = await oidc_api.post(
        "/api/v1/tasks",
        json={"input_text": "帮我给项目 A 申请一台 2 核 4G 的测试服务器", "project_id": PROJ_A},
        headers=bearer(_token(signing_key, subject="idp-bob")),
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["id"]

    # 同项目 owner 也不能看他人任务
    owner = await oidc_api.get(
        f"/api/v1/tasks/{task_id}", headers=bearer(_token(signing_key, subject="idp-alice"))
    )
    assert owner.status_code == 404
    for suffix in ("requests", "executions"):
        hidden = await oidc_api.get(
            f"/api/v1/tasks/{task_id}/{suffix}",
            headers=bearer(_token(signing_key, subject="idp-alice")),
        )
        assert hidden.status_code == 404

    visible = await oidc_api.get(
        f"/api/v1/tasks/{task_id}", headers=bearer(_token(signing_key, subject="idp-bob"))
    )
    assert visible.status_code == 200


async def test_task_creation_requires_developer_role(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.api.v1.tasks.enqueue_run", lambda *_args, **_kwargs: "inline")
    payload = {"input_text": "越权建任务", "project_id": PROJ_A}

    # dave 是 proj-a 的 viewer，低于 developer
    denied = await oidc_api.post(
        "/api/v1/tasks", json=payload, headers=bearer(_token(signing_key, subject="idp-dave"))
    )
    assert denied.status_code == 403

    allowed = await oidc_api.post(
        "/api/v1/tasks", json=payload, headers=bearer(_token(signing_key, subject="idp-bob"))
    )
    assert allowed.status_code == 202


# ------------------------------ Catalog 授权矩阵 ------------------------------


async def test_catalog_is_scoped_to_member_projects(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey
) -> None:
    dave = bearer(_token(signing_key, subject="idp-dave"))

    projects = await oidc_api.get("/api/v1/projects", headers=dave)
    assert projects.status_code == 200
    assert [item["code"] for item in projects.json()["items"]] == ["proj-a"]

    # 非成员项目详情 / 成员 / 配额均为 404
    for path in (
        f"/api/v1/projects/{PROJ_B}",
        f"/api/v1/projects/{PROJ_B}/members",
        f"/api/v1/projects/{PROJ_B}/quotas",
    ):
        hidden = await oidc_api.get(path, headers=dave)
        assert hidden.status_code == 404, path

    # 显式 project_id 不能扩大资源 / 权限 / 部署范围
    for path in (
        "/api/v1/resources",
        "/api/v1/permissions",
        "/api/v1/deployments",
    ):
        denied = await oidc_api.get(path, params={"project_id": PROJ_B}, headers=dave)
        assert denied.status_code == 403, path

    # 用户列表只含共享项目成员（proj-a 的 4 人），邮箱只对本人可见
    users = await oidc_api.get("/api/v1/users", headers=dave)
    body = users.json()
    assert body["total"] == 4
    emails = {item["username"]: item["email"] for item in body["items"]}
    assert emails["dave"] == "dave@example.com"
    assert all(value is None for name, value in emails.items() if name != "dave")

    # 资源不带 project_id：成员项目 + 未分配公共池
    resources = await oidc_api.get("/api/v1/resources", params={"limit": 100}, headers=dave)
    items = resources.json()["items"]
    assert items
    assert {item["project_id"] for item in items} <= {None, PROJ_A}

    deployments = await oidc_api.get("/api/v1/deployments", headers=dave)
    assert deployments.json()["total"] == 2
    assert all(
        item["service_name"] in {"order-service", "user-service"}
        for item in deployments.json()["items"]
    )


async def test_requests_and_approvals_membership(
    oidc_api: Any,
    signing_key: rsa.RSAPrivateKey,
    database: Database,
) -> None:
    task_id = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Task(
                id=task_id,
                user_id=BOB,
                project_id=PROJ_A,
                input_text="授权矩阵",
                status=TaskStatus.WAITING_APPROVAL,
            )
        )
        await session.flush()
        request = OpRequest(
            request_no=f"REQ-OIDC-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            type=RequestType.RESOURCE,
            project_id=PROJ_A,
            applicant_id=BOB,
            payload={"resource_type": "vm"},
            payload_hash=uuid.uuid4().hex,
            status=RequestStatus.PENDING_APPROVAL,
            risk_level=2,
            approval_required=True,
            policy_report={},
        )
        session.add(request)
        await session.flush()
        approval = Approval(
            request_id=request.id,
            task_id=task_id,
            status=ApprovalStatus.PENDING,
            required_role=UserRole.MAINTAINER,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        session.add(approval)
        await session.flush()
        request_id, approval_id = int(request.id), int(approval.id)

    member = bearer(_token(signing_key, subject="idp-carol"))  # proj-a 成员
    outsider = bearer(_token(signing_key, subject="idp-grace"))  # 仅 proj-c

    assert (
        await oidc_api.get(f"/api/v1/requests/{request_id}", headers=member)
    ).status_code == 200
    assert (
        await oidc_api.get(f"/api/v1/approvals/{approval_id}", headers=member)
    ).status_code == 200

    assert (
        await oidc_api.get(f"/api/v1/requests/{request_id}", headers=outsider)
    ).status_code == 404
    assert (
        await oidc_api.get(f"/api/v1/approvals/{approval_id}", headers=outsider)
    ).status_code == 404

    listing = await oidc_api.get("/api/v1/requests", headers=outsider)
    assert all(item["id"] != request_id for item in listing.json()["items"])

    # 非成员显式按项目过滤仍返回 403
    denied = await oidc_api.get(
        "/api/v1/requests", params={"project_id": PROJ_A}, headers=outsider
    )
    assert denied.status_code == 403


async def test_admin_endpoint_rejected_without_token_in_dev_mode(
    dev_api: Any,
) -> None:
    response = await dev_api.post(
        "/api/v1/admin/seed", headers={"X-User-Id": str(ALICE)}
    )
    assert response.status_code == 403


async def test_task_creation_uses_authenticated_user(
    oidc_api: Any, signing_key: rsa.RSAPrivateKey, database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """请求体不能指定 user_id；任务归属只取认证主体。"""
    monkeypatch.setattr("app.api.v1.tasks.enqueue_run", lambda *_args, **_kwargs: "inline")
    forged = await oidc_api.post(
        "/api/v1/tasks",
        json={
            "input_text": "归属校验",
            "project_id": PROJ_A,
            "user_id": ALICE,
        },
        headers=bearer(_token(signing_key, subject="idp-bob")),
    )
    assert forged.status_code == 422

    response = await oidc_api.post(
        "/api/v1/tasks",
        json={"input_text": "归属校验", "project_id": PROJ_A},
        headers=bearer(_token(signing_key, subject="idp-bob")),
    )
    assert response.status_code == 202, response.text
    async with database.session() as session:
        task = await session.get(Task, uuid.UUID(response.json()["id"]))
        assert task is not None
        assert task.user_id == BOB
