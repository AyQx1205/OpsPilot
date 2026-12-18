"""MCP 用户身份令牌：签发、验签与边界条件。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.ids import canonical_json
from app.mcp import auth
from app.mcp.auth import (
    TOKEN_AUDIENCE,
    TOKEN_ISSUER,
    TOKEN_VERSION,
    UserTokenError,
    mint_user_token,
    verify_user_token,
)

SECRET = "unit-test-secret"
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def _encode(payload: dict[str, Any], secret: str = SECRET) -> str:
    body = auth._b64encode(canonical_json(payload).encode("utf-8"))
    return f"{TOKEN_VERSION}.{body}.{auth._sign(body, secret)}"


def _claims(**overrides: Any) -> dict[str, Any]:
    issued = int(NOW.timestamp())
    payload: dict[str, Any] = {
        "sub": 1,
        "tool": "query_resource",
        "iat": issued,
        "exp": issued + 300,
        "jti": "unit-jti",
        "iss": TOKEN_ISSUER,
        "aud": TOKEN_AUDIENCE,
    }
    payload.update(overrides)
    return payload


def test_round_trip_returns_verified_claims() -> None:
    token = mint_user_token(7, tool="query_resource", secret=SECRET, now=NOW)

    claims = verify_user_token(
        token, tool="query_resource", secret=SECRET, now=NOW
    )

    assert claims.user_id == 7
    assert claims.tool == "query_resource"
    assert claims.jti
    assert claims.expires_at - claims.issued_at == 300


def test_jti_is_unique_per_token() -> None:
    first = verify_user_token(
        mint_user_token(1, tool="query_resource", secret=SECRET, now=NOW),
        tool="query_resource",
        secret=SECRET,
        now=NOW,
    )
    second = verify_user_token(
        mint_user_token(1, tool="query_resource", secret=SECRET, now=NOW),
        tool="query_resource",
        secret=SECRET,
        now=NOW,
    )

    assert first.jti != second.jti


def test_tampered_signature_is_rejected() -> None:
    token = mint_user_token(1, tool="query_resource", secret=SECRET, now=NOW)
    replacement = "a" if token[-1] != "a" else "b"
    tampered = token[:-1] + replacement

    with pytest.raises(UserTokenError) as excinfo:
        verify_user_token(tampered, tool="query_resource", secret=SECRET, now=NOW)

    assert excinfo.value.code == "UNAUTHORIZED"


def test_wrong_secret_is_rejected() -> None:
    token = mint_user_token(1, tool="query_resource", secret=SECRET, now=NOW)

    with pytest.raises(UserTokenError) as excinfo:
        verify_user_token(token, tool="query_resource", secret="other", now=NOW)

    assert excinfo.value.code == "UNAUTHORIZED"


def test_expired_token_is_rejected() -> None:
    token = _encode(_claims(iat=int((NOW - timedelta(minutes=10)).timestamp()),
                            exp=int((NOW - timedelta(minutes=5)).timestamp())))

    with pytest.raises(UserTokenError) as excinfo:
        verify_user_token(token, tool="query_resource", secret=SECRET, now=NOW)

    assert excinfo.value.code == "TOKEN_EXPIRED"


def test_not_yet_valid_token_is_rejected() -> None:
    token = _encode(_claims(iat=int((NOW + timedelta(minutes=10)).timestamp()),
                            exp=int((NOW + timedelta(minutes=15)).timestamp())))

    with pytest.raises(UserTokenError) as excinfo:
        verify_user_token(token, tool="query_resource", secret=SECRET, now=NOW)

    assert excinfo.value.code == "UNAUTHORIZED"


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "other-service"},
        {"iss": "other-issuer"},
        {"tool": "query_deployment"},
        {"jti": ""},
        {"sub": 0},
        {"sub": "1"},
    ],
    ids=["aud", "iss", "tool", "jti", "sub-zero", "sub-string"],
)
def test_invalid_claims_are_rejected(overrides: dict[str, Any]) -> None:
    token = _encode(_claims(**overrides))

    with pytest.raises(UserTokenError) as excinfo:
        verify_user_token(token, tool="query_resource", secret=SECRET, now=NOW)

    assert excinfo.value.code == "UNAUTHORIZED"


def test_missing_required_claim_is_rejected() -> None:
    payload = _claims()
    payload.pop("jti")

    with pytest.raises(UserTokenError):
        verify_user_token(
            _encode(payload), tool="query_resource", secret=SECRET, now=NOW
        )


def test_excessive_lifetime_is_rejected() -> None:
    issued = int(NOW.timestamp())
    payload = _claims(iat=issued, exp=issued + 7200)

    with pytest.raises(UserTokenError):
        verify_user_token(
            _encode(payload), tool="query_resource", secret=SECRET, now=NOW
        )


def test_mint_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        mint_user_token(0, tool="query_resource", secret=SECRET, now=NOW)
    with pytest.raises(ValueError):
        mint_user_token(1, tool="", secret=SECRET, now=NOW)
    with pytest.raises(ValueError):
        mint_user_token(1, tool="query_resource", secret="", now=NOW)
    with pytest.raises(ValueError):
        mint_user_token(1, tool="query_resource", secret=SECRET, ttl_seconds=0, now=NOW)
