"""
clock.py — Single source of "now" (architecture §5.3).

All code takes time from a Clock so tests can freeze and advance it instead of
waiting in real time. Times are always timezone-aware UTC; convert to IST only
for display.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FrozenClock(Clock):
    """Test clock: returns a fixed instant until advanced."""

    def __init__(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FrozenClock needs a timezone-aware datetime")
        self._now = at.astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta


def to_ist(value: datetime) -> datetime:
    return value.astimezone(IST)


#: Process-wide clock; tests pass a FrozenClock explicitly instead of patching this.
system_clock = Clock()
