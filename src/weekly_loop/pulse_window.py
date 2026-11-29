"""
pulse_window.py — the weekly pulse window and the claim on its reviews (plan task 2.4).

One window per week, published once (plan 2.4; arch invariant 5, ADR-9):

    window = [previous published window_end, cut-off)

The **cut-off** is taken by the scheduled run *after* it has stored its own reviews, so reviews it
just stored fall inside its window. Every review with ``pulse_window_id IS NULL`` and
``ingested_on <= cut-off`` belongs to that window. (The cut-off is read after the store, and
``ingested_on`` before it, so "at or before" is the right test.)

* **Manual runs (Wednesday, Thursday...) are previews.** They call ``preview_window`` /
  ``unclaimed_reviews``, which only read. Nothing is claimed, so reviews fetched on both days stay in
  the same open window until Monday.
* **Only a validated, published scheduled run claims.** It calls ``claim_window`` inside the
  transaction that persists its pulse; the claim commits with the pulse. When the validators block the
  run, the claim must be undone: wrap the claim in ``session.begin_nested()`` and roll the savepoint
  back (see ``tests/unit/test_pulse_window.py``), or roll the transaction back. Either way the reviews
  stay unclaimed for the next run.
* **A missed Monday** needs no special case: the window just stays open and the next scheduled run
  covers everything unclaimed, up to its cut-off.
* **The first window** has no previous end. It starts at the beginning (IST) of the earliest unclaimed
  review's date, so it covers the whole backfill; with nothing to claim it falls back to the cut-off
  minus ``review_backfill_weeks``.
* A window with zero reviews is valid: the run still publishes the short "no new reviews" pulse (2.16).
* ``claim_window`` flushes but never commits; the orchestrator owns the transaction.

Logging carries counts and dates only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import IST
from src.core.config import settings
from src.core.db import PulseWindow, Review
from src.core.logging import get_logger

log = get_logger(__name__)


class WindowError(RuntimeError):
    """The cut-off cannot form a valid window (it is not after the previous window's end)."""


@dataclass(frozen=True)
class WindowPreview:
    """What a window would contain right now. Read-only; nothing is claimed."""

    window_start: datetime
    window_end: datetime  # the cut-off
    review_count: int
    first_review_date: date | None
    last_review_date: date | None
    is_first: bool  # no previous published window: this one covers the backfill


@dataclass(frozen=True)
class ClaimedWindow:
    pulse_window_id: str
    window_start: datetime
    window_end: datetime
    review_count: int
    first_review_date: date | None  # the pulse states both the window and the dates it covers
    last_review_date: date | None
    is_first: bool

    def summary(self) -> dict[str, Any]:
        return {
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "review_count": self.review_count,
            "first_review_date": self.first_review_date.isoformat()
            if self.first_review_date
            else None,
            "last_review_date": self.last_review_date.isoformat()
            if self.last_review_date
            else None,
            "is_first": self.is_first,
        }


def _claimable(cutoff: datetime):
    return (Review.pulse_window_id.is_(None), Review.ingested_on <= cutoff)


def _start_of_day_ist(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(UTC)


async def previous_window_end(session: AsyncSession) -> datetime | None:
    """End of the latest published window, or None before the first pulse."""
    return (await session.execute(select(func.max(PulseWindow.window_end)))).scalar_one_or_none()


async def _bounds(
    session: AsyncSession, cutoff: datetime
) -> tuple[datetime, bool, int, date | None, date | None]:
    if cutoff.tzinfo is None:
        raise ValueError("naive cut-off; pass a timezone-aware value (use the Clock)")
    cutoff = cutoff.astimezone(UTC)
    previous = await previous_window_end(session)
    if previous is not None and cutoff <= previous:
        raise WindowError("cut-off is not after the previous window's end")
    count, first, last = (
        await session.execute(
            select(func.count(), func.min(Review.review_date), func.max(Review.review_date)).where(
                *_claimable(cutoff)
            )
        )
    ).one()
    if previous is not None:
        start = previous
    elif first is not None:
        start = _start_of_day_ist(first)
    else:
        start = cutoff - timedelta(weeks=settings.review_backfill_weeks)
    return start, previous is None, count, first, last


async def preview_window(session: AsyncSession, cutoff: datetime) -> WindowPreview:
    """Read-only: the window a run with this cut-off would claim. Used by manual (preview) runs."""
    start, is_first, count, first, last = await _bounds(session, cutoff)
    return WindowPreview(start, cutoff.astimezone(UTC), count, first, last, is_first)


async def unclaimed_reviews(session: AsyncSession, cutoff: datetime) -> list[Review]:
    """The reviews in the open window, in a fixed order (oldest first, ID breaks ties)."""
    rows = await session.execute(
        select(Review)
        .where(*_claimable(cutoff.astimezone(UTC)))
        .order_by(Review.review_date, Review.ingested_on, Review.synthetic_review_id)
    )
    return list(rows.scalars())


async def window_reviews(session: AsyncSession, pulse_window_id: str) -> list[Review]:
    rows = await session.execute(
        select(Review)
        .where(Review.pulse_window_id == pulse_window_id)
        .order_by(Review.review_date, Review.ingested_on, Review.synthetic_review_id)
    )
    return list(rows.scalars())


async def claim_window(session: AsyncSession, cutoff: datetime) -> ClaimedWindow:
    """
    Create the window and claim every unclaimed review at or before the cut-off.

    Call it only for a scheduled run that will publish, inside the transaction that persists the pulse.
    Flushes; does not commit. To undo it (validators blocked the run) roll back the enclosing
    ``begin_nested()`` savepoint or the transaction.
    """
    start, is_first, _, _, _ = await _bounds(session, cutoff)
    end = cutoff.astimezone(UTC)
    window = PulseWindow(window_start=start, window_end=end, is_manual=False)
    session.add(window)
    await session.flush()
    await session.execute(
        update(Review)
        .where(*_claimable(end))
        .values(pulse_window_id=window.pulse_window_id)
        .execution_options(synchronize_session=False)
    )
    count, first, last = (
        await session.execute(
            select(func.count(), func.min(Review.review_date), func.max(Review.review_date)).where(
                Review.pulse_window_id == window.pulse_window_id
            )
        )
    ).one()
    claimed = ClaimedWindow(window.pulse_window_id, start, end, count, first, last, is_first)
    log.info("pulse_window_claimed", category="weekly_loop", **claimed.summary())
    return claimed
