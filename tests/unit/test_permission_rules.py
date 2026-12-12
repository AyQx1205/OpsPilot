from __future__ import annotations

from datetime import UTC, datetime

from app.db.models.enums import PermissionStatus
from app.services.permission_service import is_grant_active

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def test_active_without_expiry_is_valid() -> None:
    assert is_grant_active(status=PermissionStatus.ACTIVE, expires_at=None, now=NOW) is True


def test_active_with_future_expiry_is_valid() -> None:
    assert (
        is_grant_active(
            status=PermissionStatus.ACTIVE,
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            now=NOW,
        )
        is True
    )


def test_active_but_expired_is_invalid() -> None:
    assert (
        is_grant_active(
            status=PermissionStatus.ACTIVE,
            expires_at=datetime(2025, 1, 1, tzinfo=UTC),
            now=NOW,
        )
        is False
    )


def test_expiry_boundary_is_exclusive() -> None:
    assert is_grant_active(status=PermissionStatus.ACTIVE, expires_at=NOW, now=NOW) is False


def test_revoked_or_expired_status_is_invalid() -> None:
    assert is_grant_active(status=PermissionStatus.REVOKED, expires_at=None, now=NOW) is False
    assert is_grant_active(status=PermissionStatus.EXPIRED, expires_at=None, now=NOW) is False


def test_plain_string_status_is_supported() -> None:
    assert is_grant_active(status="active", expires_at=None, now=NOW) is True
    assert is_grant_active(status="revoked", expires_at=None, now=NOW) is False
