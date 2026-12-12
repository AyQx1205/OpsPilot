"""可注入时钟。

业务规则（部署窗口、审批超时、重复申请窗口）不允许直接调用
datetime.now()，必须通过这里取时间，测试时替换为 FrozenClock。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta


class Clock:
    """系统时钟，返回带时区的 UTC 时间。"""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def today(self) -> date:
        return self.now().date()

    def monotonic(self) -> float:
        import time

        return time.monotonic()


class FrozenClock(Clock):
    """测试用固定时钟，可手动推进。"""

    def __init__(self, instant: datetime) -> None:
        if instant.tzinfo is None:
            raise ValueError("FrozenClock 需要带时区的时间")
        self._instant = instant

    def now(self) -> datetime:
        return self._instant

    def today(self) -> date:
        return self._instant.date()

    def set(self, instant: datetime) -> None:
        if instant.tzinfo is None:
            raise ValueError("FrozenClock 需要带时区的时间")
        self._instant = instant

    def advance(self, **kwargs: float) -> None:
        self._instant = self._instant + timedelta(**kwargs)


_default_clock: Clock = Clock()


def default_clock() -> Clock:
    return _default_clock


def set_default_clock(clock: Clock) -> None:
    """供测试替换全局时钟。"""
    global _default_clock
    _default_clock = clock


def now() -> datetime:
    return _default_clock.now()


def today() -> date:
    return _default_clock.today()
