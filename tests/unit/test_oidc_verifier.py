"""OIDC JWT 验签与 JWKS 缓存单测（不依赖网络与数据库）。

覆盖：签名/iss/aud/exp/nbf/sub/kid 校验、非对称算法白名单、忽略 jku/x5u、
JWKS TTL 刷新、未知 kid 单次刷新、刷新冷却、IdP 不可用与 key rotation。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import AuthMode, Settings
from app.core.oidc import (
    AuthUnavailable,
    JwksCache,
    JwtVerifier,
    TokenInvalid,
    get_verifier,
    reset_verifiers,
)

ISSUER = "https://idp.example.com/"
AUDIENCE = "opspilot-api"
JWKS_URL = "https://idp.example.com/.well-known/jwks.json"
KID = "key-1"

STRONG_APP_CREDENTIALS: dict[str, Any] = {
    "admin_token": "Zq7Rm2Xv9Kp4Lw8Nc3Vb6Ht1Js5Gd0Fy",
    "mcp_service_token": "Xr4Km8Qp2Zv7Nc3Wb9Lt5Hs1Jd6Gf0Ya",
    "mcp_user_token_secret": "Wm6Qz2Vr9Kp4Xc8Nb3Lt7Hs1Jd5Gf0Ya",
}
STRONG_COMPONENTS: dict[str, Any] = {
    "postgres_password": "Kx8Qm3Vz7Rp2Lc6Nb9Wt4Hs1Jd5Gf0Ya",
    "redis_password": "Vq3Zp8Km2Xr7Nc4Wb9Lt1Hs5Jd6Gf0Ya",
}


def _private_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _public_jwk(private_key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    public_numbers = private_key.public_key().public_numbers()
    import base64

    def _b64(value: int) -> str:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64(public_numbers.n),
        "e": _b64(public_numbers.e),
    }


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "auth_mode": AuthMode.OIDC_JWT,
        "oidc_issuer": ISSUER,
        "oidc_audience": AUDIENCE,
        "oidc_jwks_url": JWKS_URL,
        **STRONG_APP_CREDENTIALS,
        **STRONG_COMPONENTS,
    }
    base.update(overrides)
    return Settings(**base)


def _token(
    key: rsa.RSAPrivateKey,
    *,
    kid: str = KID,
    algorithm: str = "RS256",
    claims: dict[str, Any] | None = None,
    headers: dict[str, Any] | None = None,
) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": "idp-alice",
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": int(now.timestamp()),
        "nbf": int((now - timedelta(seconds=5)).timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    payload.update(claims or {})
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid, **(headers or {})})


class FakeJwks:
    """可变的 JWKS 数据源，模拟 IdP 与 key rotation。"""

    def __init__(self, keys: list[dict[str, Any]] | None = None) -> None:
        self.document: dict[str, Any] = {"keys": keys or []}
        self.available = True
        self.calls = 0

    async def fetch(self, _cache: JwksCache) -> dict[str, Any]:
        self.calls += 1
        if not self.available:
            raise AuthUnavailable("down")
        return {"keys": list(self.document["keys"])}

    def add(self, key: dict[str, Any]) -> None:
        self.document["keys"] = [*self.document["keys"], key]

    def remove(self, kid: str) -> None:
        self.document["keys"] = [
            item for item in self.document["keys"] if item.get("kid") != kid
        ]


@pytest.fixture
def rsa_key() -> rsa.RSAPrivateKey:
    return _private_key()


@pytest.fixture
def jwks(rsa_key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch) -> FakeJwks:
    fake = FakeJwks([_public_jwk(rsa_key, KID)])
    monkeypatch.setattr(JwksCache, "_fetch_http", fake.fetch)
    reset_verifiers()
    yield fake
    reset_verifiers()


def _verifier(settings: Settings) -> JwtVerifier:
    return JwtVerifier(
        settings,
        cache=JwksCache(
            jwks_url=settings.oidc_jwks_url,
            ttl_seconds=settings.oidc_jwks_ttl_seconds,
            refresh_cooldown_seconds=settings.oidc_jwks_refresh_cooldown_seconds,
            timeout_seconds=settings.oidc_http_timeout_seconds,
            fetcher=lambda: _current_fetch(),
        ),
    )


# 当前测试注入的 fetcher（fixture 内替换）
_fetch_impl: Any = None


def _current_fetch() -> Any:
    assert _fetch_impl is not None
    return _fetch_impl()


@pytest.fixture(autouse=True)
def _wire_fetcher(jwks: FakeJwks) -> Any:
    global _fetch_impl

    async def fetch() -> dict[str, Any]:
        return await jwks.fetch(None)  # type: ignore[arg-type]

    _fetch_impl = fetch
    yield
    _fetch_impl = None


async def test_valid_token_verifies_and_returns_subject(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings())
    claims = await verifier.verify(_token(rsa_key))
    assert claims["sub"] == "idp-alice"
    assert claims["aud"] == AUDIENCE


async def test_signature_from_other_key_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings())
    attacker = _private_key()
    with pytest.raises(TokenInvalid):
        await verifier.verify(_token(attacker))


async def test_expired_and_not_yet_valid_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings(oidc_leeway_seconds=0))
    now = datetime.now(UTC)
    expired = _token(rsa_key, claims={"exp": int((now - timedelta(seconds=30)).timestamp())})
    with pytest.raises(TokenInvalid):
        await verifier.verify(expired)

    future_nbf = _token(
        rsa_key, claims={"nbf": int((now + timedelta(minutes=5)).timestamp())}
    )
    with pytest.raises(TokenInvalid):
        await verifier.verify(future_nbf)


async def test_wrong_issuer_or_audience_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings())
    for claims in ({"iss": "https://evil.example.com/"}, {"aud": "other-api"}):
        with pytest.raises(TokenInvalid):
            await verifier.verify(_token(rsa_key, claims=claims))


async def test_required_claims_missing_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings())
    # nbf 不是必需 claim；其余核心 claim 缺失必须拒绝
    for claim in ("sub", "exp", "iss", "aud"):
        payload = {
            "sub": "idp-alice",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        }
        payload.pop(claim)
        token = jwt.encode(
            payload,
            rsa_key,
            algorithm="RS256",
            headers={"kid": KID},
        )
        with pytest.raises(TokenInvalid):
            await verifier.verify(token)


async def test_missing_nbf_is_accepted(rsa_key: rsa.RSAPrivateKey) -> None:
    """标准 OIDC access token 不一定包含 nbf；缺失时应正常验签。"""
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "idp-alice",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        rsa_key,
        algorithm="RS256",
        headers={"kid": KID},
    )
    verifier = _verifier(_settings())
    claims = await verifier.verify(token)
    assert claims["sub"] == "idp-alice"
    assert "nbf" not in claims


async def test_invalid_nbf_type_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    """nbf 存在时必须是整数时间戳；字符串与浮点都拒绝。"""
    verifier = _verifier(_settings(oidc_leeway_seconds=0))
    for bad_value in ("not-a-number", 1.5, [1, 2]):
        token = _token(
            rsa_key,
            claims={"nbf": bad_value},
        )
        with pytest.raises(TokenInvalid):
            await verifier.verify(token)


async def test_symmetric_and_none_algorithms_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings())
    hs_token = jwt.encode(
        {"sub": "idp-alice", "iss": ISSUER, "aud": AUDIENCE, "iat": 1, "nbf": 1, "exp": 9999999999},
        "a-strong-shared-secret-with-enough-length-2026",
        algorithm="HS256",
        headers={"kid": KID},
    )
    with pytest.raises(TokenInvalid):
        await verifier.verify(hs_token)

    none_token = jwt.encode(
        {"sub": "idp-alice", "iss": ISSUER, "aud": AUDIENCE, "iat": 1, "nbf": 1, "exp": 9999999999},
        key=None,
        algorithm="none",
        headers={"kid": KID},
    )
    with pytest.raises(TokenInvalid):
        await verifier.verify(none_token)


async def test_missing_or_empty_kid_rejected(rsa_key: rsa.RSAPrivateKey) -> None:
    verifier = _verifier(_settings())
    token = jwt.encode(
        {
            "sub": "idp-alice",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "nbf": int(datetime.now(UTC).timestamp()) - 5,
            "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        },
        rsa_key,
        algorithm="RS256",
        headers={"kid": ""},
    )
    with pytest.raises(TokenInvalid):
        await verifier.verify(token)


async def test_jku_header_is_ignored(rsa_key: rsa.RSAPrivateKey) -> None:
    """即使 token 声明了 jku，也只使用配置的 JWKS。"""
    verifier = _verifier(_settings())
    token = _token(
        rsa_key,
        headers={"jku": "https://evil.example.com/jwks.json", "x5u": "https://evil/x"},
    )
    claims = await verifier.verify(token)
    assert claims["sub"] == "idp-alice"

    # 攻击者用自己密钥签名、并在头里指向自己的 JWKS：仍应被拒绝
    attacker = _private_key()
    forged = _token(attacker, headers={"jku": "https://evil.example.com/jwks.json"})
    with pytest.raises(TokenInvalid):
        await verifier.verify(forged)


async def test_unknown_kid_triggers_single_refresh_and_cooldown(
    rsa_key: rsa.RSAPrivateKey, jwks: FakeJwks
) -> None:
    verifier = _verifier(_settings(oidc_jwks_refresh_cooldown_seconds=60))
    await verifier.verify(_token(rsa_key))
    assert jwks.calls == 1

    # key rotation：新 kid 加入 JWKS 后，一次强制刷新即可验签成功
    rotated = _private_key()
    jwks.add(_public_jwk(rotated, "key-2"))
    claims = await verifier.verify(_token(rotated, kid="key-2"))
    assert claims["sub"] == "idp-alice"
    assert jwks.calls == 2

    # 冷却期内再次出现未知 kid：不再刷新，直接 401
    with pytest.raises(TokenInvalid):
        await verifier.verify(_token(rotated, kid="key-unknown"))
    assert jwks.calls == 2


async def test_ttl_expiry_refreshes_keys(
    rsa_key: rsa.RSAPrivateKey, jwks: FakeJwks, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    cache = JwksCache(
        jwks_url=JWKS_URL,
        ttl_seconds=10,
        refresh_cooldown_seconds=0,
        timeout_seconds=1,
        fetcher=lambda: _current_fetch(),
        clock=lambda: now[0],
    )
    verifier = JwtVerifier(_settings(), cache=cache)
    await verifier.verify(_token(rsa_key))
    assert jwks.calls == 1

    # 未过 TTL：命中缓存
    await verifier.verify(_token(rsa_key))
    assert jwks.calls == 1

    # 过期后自动刷新
    now[0] += 11
    await verifier.verify(_token(rsa_key))
    assert jwks.calls == 2


async def test_idp_unavailable_without_cache_is_503() -> None:
    fake = FakeJwks([])
    fake.available = False
    verifier = JwtVerifier(_settings(), cache=_cache_with(fake))
    key = _private_key()
    with pytest.raises(AuthUnavailable):
        await verifier.verify(_token(key))


async def test_idp_unavailable_with_cached_key_still_verifies(
    rsa_key: rsa.RSAPrivateKey, jwks: FakeJwks
) -> None:
    """缓存未过期时 IdP 不可用可继续使用缓存 key（不触发刷新）。"""
    verifier = _verifier(_settings())
    await verifier.verify(_token(rsa_key))
    calls_after_first = jwks.calls
    jwks.available = False
    claims = await verifier.verify(_token(rsa_key))
    assert claims["sub"] == "idp-alice"
    assert jwks.calls == calls_after_first  # 未过期，不尝试刷新


async def test_ttl_expired_refresh_failure_is_503_without_stale_key(
    rsa_key: rsa.RSAPrivateKey, jwks: FakeJwks
) -> None:
    """TTL 过期且刷新失败时必须 503，不能回退使用过期公钥。"""
    now = [2000.0]
    cache = JwksCache(
        jwks_url=JWKS_URL,
        ttl_seconds=10,
        refresh_cooldown_seconds=0,
        timeout_seconds=1,
        fetcher=lambda: _current_fetch(),
        clock=lambda: now[0],
    )
    verifier = JwtVerifier(_settings(), cache=cache)
    await verifier.verify(_token(rsa_key))

    now[0] += 11  # 超过 TTL
    jwks.available = False
    with pytest.raises(AuthUnavailable):
        await verifier.verify(_token(rsa_key))
    assert cache.key_count >= 1  # 缓存仍在，但已过期，不允许继续使用


def _cache_with(fake: FakeJwks) -> JwksCache:
    return JwksCache(
        jwks_url=JWKS_URL,
        ttl_seconds=300,
        refresh_cooldown_seconds=30,
        timeout_seconds=1,
        fetcher=lambda: fake.fetch(None),  # type: ignore[arg-type]
    )


def test_get_verifier_reuses_instance_and_reset_clears() -> None:
    settings = _settings()
    first = get_verifier(settings)
    second = get_verifier(settings)
    assert first is second
    reset_verifiers()
    assert get_verifier(settings) is not first


def test_verifier_requires_oidc_mode() -> None:
    with pytest.raises(ValueError):
        JwtVerifier(_settings(auth_mode=AuthMode.DEV_HEADER))
