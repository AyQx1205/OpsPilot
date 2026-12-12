from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.core.clock import Clock, FrozenClock, default_clock, now, set_default_clock


def test_system_clock_is_timezone_aware() -> None:
    moment = Clock().now()

    assert moment.tzinfo is not None
    assert moment.utcoffset() is not None


def test_frozen_clock_now_today_and_advance() -> None:
    start = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    clock = FrozenClock(start)

    assert clock.now() == start
    assert clock.today().isoformat() == "2026-12-12"

    clock.advance(hours=3)
    assert clock.now() == datetime(2026, 12, 12, 13, 0, tzinfo=UTC)


def test_frozen_clock_requires_timezone() -> None:
    with pytest.raises(ValueError):
        FrozenClock(datetime(2026, 12, 12, 10, 0))


def test_module_helpers_follow_default_clock() -> None:
    original = default_clock()
    fixed = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    set_default_clock(FrozenClock(fixed))
    try:
        assert now() == fixed
    finally:
        set_default_clock(original)
