"""Pulse window management (task 2.4): weekly window, claim on publish only, previews claim nothing."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from src.core.db import PulseWindow, Review
from src.weekly_loop.pulse_window import (
    WindowError,
    claim_window,
    preview_window,
    previous_window_end,
    unclaimed_reviews,
    window_reviews,
)

MON1 = datetime(2026, 11, 30, 3, 30, tzinfo=UTC)  # Monday 09:00 IST
MON2 = MON1 + timedelta(days=7)
WED = MON1 + timedelta(days=-5, hours=6)


def review(rid: str, ingested: datetime, day: date | None = None) -> Review:
    return Review(
        synthetic_review_id=f"rev-{rid}",
        hashed_store_id=f"h-{rid}",
        rating=3,
        text_redacted="some text here",
        review_date=day or ingested.date(),
        ingested_on=ingested,
    )


async def add(session, *reviews: Review) -> None:
    session.add_all(reviews)
    await session.flush()


async def claimed_ids(session) -> set[str]:
    rows = await session.execute(
        select(Review.synthetic_review_id).where(Review.pulse_window_id.is_not(None))
    )
    return set(rows.scalars())


class TestFirstWindow:
    async def test_covers_the_backfill_from_the_earliest_review_date(self, db_session):
        await add(
            db_session,
            review("old", MON1 - timedelta(days=60), date(2026, 10, 2)),
            review("new", MON1 - timedelta(hours=3), date(2026, 11, 29)),
        )
        w = await claim_window(db_session, MON1)
        # 2 Oct 00:00 IST = 1 Oct 18:30 UTC
        assert w.is_first and w.window_start == datetime(2026, 10, 1, 18, 30, tzinfo=UTC)
        assert w.window_end == MON1 and w.review_count == 2
        assert (w.first_review_date, w.last_review_date) == (date(2026, 10, 2), date(2026, 11, 29))

    async def test_an_empty_first_window_falls_back_to_the_backfill_weeks(self, db_session):
        w = await claim_window(db_session, MON1)
        assert w.is_first and w.review_count == 0
        assert w.window_start == MON1 - timedelta(weeks=10)
        assert w.first_review_date is None and w.last_review_date is None


class TestWeeklyWindows:
    async def test_the_next_window_starts_where_the_last_one_ended(self, db_session):
        await add(db_session, review("a", MON1 - timedelta(days=1)))
        first = await claim_window(db_session, MON1)
        await add(db_session, review("b", MON1 + timedelta(days=2)))
        second = await claim_window(db_session, MON2)
        assert not second.is_first and second.window_start == first.window_end == MON1
        assert second.window_end == MON2 and second.review_count == 1
        assert await previous_window_end(db_session) == MON2

    async def test_no_review_lands_in_two_windows(self, db_session):
        await add(
            db_session,
            review("a", MON1 - timedelta(days=1)),
            review("b", MON1 - timedelta(hours=1)),
        )
        first = await claim_window(db_session, MON1)
        await add(db_session, review("c", MON1 + timedelta(days=1)))
        second = await claim_window(db_session, MON2)
        ids1 = {
            r.synthetic_review_id for r in await window_reviews(db_session, first.pulse_window_id)
        }
        ids2 = {
            r.synthetic_review_id for r in await window_reviews(db_session, second.pulse_window_id)
        }
        assert ids1 == {"rev-a", "rev-b"} and ids2 == {"rev-c"} and not ids1 & ids2

    async def test_reviews_stored_after_the_cutoff_wait_for_the_next_window(self, db_session):
        await add(db_session, review("in", MON1), review("after", MON1 + timedelta(seconds=1)))
        w = await claim_window(db_session, MON1)  # at-or-before: "in" is claimed
        assert w.review_count == 1 and await claimed_ids(db_session) == {"rev-in"}

    async def test_a_missed_monday_leaves_the_window_open_for_the_next_run(self, db_session):
        await add(db_session, review("a", MON1 - timedelta(days=1)))
        first = await claim_window(db_session, MON1)
        # MON2 never runs; reviews pile up for two weeks
        await add(
            db_session, review("b", MON1 + timedelta(days=3)), review("c", MON2 + timedelta(days=3))
        )
        third = await claim_window(db_session, MON2 + timedelta(days=7))
        assert third.window_start == first.window_end and third.review_count == 2

    async def test_a_review_seen_late_is_claimed_by_the_run_that_stored_it(self, db_session):
        """ADR-9: membership is by assignment, not by review_date."""
        await add(
            db_session, review("old-but-new-to-us", MON1 - timedelta(hours=1), date(2026, 11, 1))
        )
        w = await claim_window(db_session, MON1)
        assert w.review_count == 1 and w.first_review_date == date(2026, 11, 1)

    async def test_a_zero_review_window_is_still_a_window(self, db_session):
        await claim_window(db_session, MON1)
        w = await claim_window(db_session, MON2)
        assert w.review_count == 0 and w.window_start == MON1 and w.window_end == MON2
        assert (
            await db_session.execute(select(func.count()).select_from(PulseWindow))
        ).scalar_one() == 2


class TestPreviewsClaimNothing:
    async def test_wednesday_and_thursday_see_the_same_open_window(self, db_session):
        await add(db_session, review("tue", WED - timedelta(days=1)), review("wed", WED))
        wed = await preview_window(db_session, WED + timedelta(hours=1))
        await add(db_session, review("thu", WED + timedelta(days=1)))
        thu = await preview_window(db_session, WED + timedelta(days=1, hours=1))
        assert wed.window_start == thu.window_start  # same open window
        assert (wed.review_count, thu.review_count) == (
            2,
            3,
        )  # Thursday adds to it, nothing double-counted
        assert await claimed_ids(db_session) == set()
        assert (
            await db_session.execute(select(func.count()).select_from(PulseWindow))
        ).scalar_one() == 0

    async def test_previews_do_not_disturb_mondays_claim(self, db_session):
        await add(
            db_session,
            review("tue", WED - timedelta(days=1)),
            review("thu", WED + timedelta(days=1)),
        )
        await preview_window(db_session, WED + timedelta(hours=1))
        await unclaimed_reviews(db_session, WED + timedelta(days=1, hours=1))
        monday = await claim_window(db_session, MON1)
        assert monday.review_count == 2

    async def test_preview_after_a_published_window_starts_from_its_end(self, db_session):
        await add(db_session, review("a", MON1 - timedelta(days=1)))
        await claim_window(db_session, MON1)
        await add(db_session, review("b", MON1 + timedelta(days=2)))
        p = await preview_window(db_session, MON1 + timedelta(days=3))
        assert p.window_start == MON1 and p.review_count == 1 and not p.is_first

    async def test_unclaimed_reviews_come_in_a_fixed_order(self, db_session):
        t = MON1 - timedelta(days=1)
        await add(
            db_session,
            review("b", t, date(2026, 11, 28)),
            review("a", t, date(2026, 11, 28)),
            review("c", t, date(2026, 11, 27)),
        )
        got = [r.synthetic_review_id for r in await unclaimed_reviews(db_session, MON1)]
        assert got == ["rev-c", "rev-a", "rev-b"]


class TestBlockedRunLeavesReviewsUnclaimed:
    async def test_rolling_back_the_savepoint_undoes_window_and_claim(self, db_session):
        await add(
            db_session,
            review("a", MON1 - timedelta(days=1)),
            review("b", MON1 - timedelta(hours=2)),
        )
        await db_session.commit()
        nested = await db_session.begin_nested()
        w = await claim_window(db_session, MON1)
        assert w.review_count == 2
        await nested.rollback()  # the validators blocked the run
        assert await claimed_ids(db_session) == set()
        assert await previous_window_end(db_session) is None
        again = await claim_window(db_session, MON2)  # next run picks them up, from the start
        assert again.review_count == 2 and again.is_first

    async def test_committing_keeps_the_claim(self, db_session):
        await add(db_session, review("a", MON1 - timedelta(days=1)))
        await claim_window(db_session, MON1)
        await db_session.commit()
        assert await claimed_ids(db_session) == {"rev-a"}


class TestValidation:
    async def test_a_cutoff_not_after_the_previous_end_is_refused(self, db_session):
        await claim_window(db_session, MON1)
        for bad in (MON1, MON1 - timedelta(hours=1)):
            with pytest.raises(WindowError):
                await claim_window(db_session, bad)
            with pytest.raises(WindowError):
                await preview_window(db_session, bad)

    async def test_a_naive_cutoff_is_refused(self, db_session):
        with pytest.raises(ValueError, match="naive"):
            await claim_window(db_session, datetime(2026, 11, 30, 3, 30))

    async def test_the_summary_has_counts_and_dates_only(self, db_session):
        await add(db_session, review("a", MON1 - timedelta(days=1)))
        w = await claim_window(db_session, MON1)
        assert set(w.summary()) == {
            "window_start", "window_end", "review_count", "first_review_date", "last_review_date", "is_first",
        }  # fmt: skip
