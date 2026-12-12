from __future__ import annotations

from decimal import Decimal

from app.db.models.enums import ResourceType
from app.services.quota_service import QuotaUsage, evaluate_request

USAGE = QuotaUsage(
    resource_type=ResourceType.VM,
    cpu_limit=Decimal("16"),
    memory_limit_gb=Decimal("32"),
    max_count=8,
    used_cpu=Decimal("8"),
    used_memory_gb=Decimal("16"),
    used_count=3,
)


def test_remaining_is_limit_minus_used() -> None:
    assert USAGE.remaining_cpu == Decimal("8")
    assert USAGE.remaining_memory_gb == Decimal("16")
    assert USAGE.remaining_count == 5


def test_remaining_count_never_negative() -> None:
    over_used = QuotaUsage(
        resource_type=ResourceType.VM,
        cpu_limit=Decimal("4"),
        memory_limit_gb=Decimal("8"),
        max_count=2,
        used_cpu=Decimal("8"),
        used_memory_gb=Decimal("16"),
        used_count=5,
    )

    assert over_used.remaining_cpu == Decimal("-4")
    assert over_used.remaining_count == 0


def test_request_within_quota_fits() -> None:
    fits, violations = evaluate_request(USAGE, cpu=4, memory_gb=8, count=1)

    assert fits is True
    assert violations == []


def test_request_exactly_at_limit_fits() -> None:
    fits, violations = evaluate_request(USAGE, cpu=8, memory_gb=16, count=5)

    assert fits is True
    assert violations == []


def test_request_reports_every_violated_dimension() -> None:
    fits, violations = evaluate_request(USAGE, cpu=16, memory_gb=32, count=6)

    assert fits is False
    assert violations == ["cpu", "memory_gb", "count"]


def test_default_count_is_one() -> None:
    fits, violations = evaluate_request(USAGE, cpu=1, memory_gb=1)

    assert fits is True
    assert violations == []
