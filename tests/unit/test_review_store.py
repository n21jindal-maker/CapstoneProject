"""Review store (task 2.3): persistence, dedup before window assignment, untouched existing rows."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from src.core.clock import FrozenClock
from src.core.db import PulseWindow, Review
from src.core.hashing import hashed_store_id
from src.weekly_loop.review_redactor import RedactedReview
from src.weekly_loop.review_store import store_reviews

T0 = datetime(2026, 12, 7, 3, 30, tzinfo=UTC)


def red(
    rid: str, text: str = "withdrawal stuck", rating: int = 2, day: int = 3, sid: str | None = None
):
    return RedactedReview(
        synthetic_review_id=sid or f"rev-{rid}",
        hashed_store_id=hashed_store_id(rid),
        rating=rating,
        text_redacted=text,
        review_date=date(2026, 12, day),
        created_at=datetime(2026, 12, day, 5, 0, tzinfo=UTC),
    )


async def count(session) -> int:
    return (await session.execute(select(func.count()).select_from(Review))).scalar_one()


async def test_stores_every_column_and_leaves_the_review_unclaimed(db_session):
    result = await store_reviews(
        db_session, [red("a", "KYC pending for days", 1)], clock=FrozenClock(T0)
    )
    await db_session.commit()
    assert (result.received, result.inserted, result.already_stored, result.duplicate_in_batch) == (
        1,
        1,
        0,
        0,
    )
    row = (await db_session.execute(select(Review))).scalar_one()
    assert row.synthetic_review_id == "rev-a"
    assert row.hashed_store_id == hashed_store_id("a")
    assert (row.rating, row.title, row.text_redacted) == (1, None, "KYC pending for days")
    assert row.review_date == date(2026, 12, 3)
    assert row.ingested_on == T0 and row.ingested_on.tzinfo is not None
    assert row.pulse_window_id is None


async def test_the_same_review_in_two_fetches_is_stored_once(db_session):
    await store_reviews(db_session, [red("a"), red("b")], clock=FrozenClock(T0))
    await db_session.commit()
    again = await store_reviews(
        db_session, [red("b", sid="rev-new"), red("c")], clock=FrozenClock(T0)
    )
    await db_session.commit()
    assert (again.inserted, again.already_stored) == (1, 1)
    assert await count(db_session) == 3


async def test_a_repeat_inside_one_batch_is_stored_once(db_session):
    result = await store_reviews(db_session, [red("a"), red("a", sid="rev-dup"), red("b")])
    assert (result.received, result.inserted, result.duplicate_in_batch) == (3, 2, 1)
    ids = set((await db_session.execute(select(Review.synthetic_review_id))).scalars())
    assert ids == {"rev-a", "rev-b"}  # the first occurrence wins


async def test_a_stored_review_is_left_exactly_as_it_was(db_session):
    """Edge-cases 2.4 and 2.5: no new window, no new text, no new ingested_on for a review seen again."""
    await store_reviews(db_session, [red("a", "original text", 2)], clock=FrozenClock(T0))
    window = PulseWindow(window_start=T0 - timedelta(days=7), window_end=T0)
    db_session.add(window)
    await db_session.flush()
    row = (await db_session.execute(select(Review))).scalar_one()
    window_id = window.pulse_window_id
    row.pulse_window_id = window_id
    await db_session.commit()

    later = FrozenClock(T0 + timedelta(days=7))
    result = await store_reviews(
        db_session, [red("a", "EDITED text", 5, sid="rev-other")], clock=later
    )
    await db_session.commit()
    db_session.expire_all()
    row = (await db_session.execute(select(Review))).scalar_one()
    assert result.inserted == 0 and result.already_stored == 1
    assert (row.text_redacted, row.rating, row.synthetic_review_id) == ("original text", 2, "rev-a")
    assert row.ingested_on == T0
    assert row.pulse_window_id == window_id  # never re-windowed


async def test_one_ingested_on_instant_per_call(db_session):
    clock = FrozenClock(T0)
    await store_reviews(db_session, [red("a"), red("b")], clock=clock)
    clock.advance(timedelta(days=7))
    await store_reviews(db_session, [red("c")], clock=clock)
    await db_session.commit()
    stamps = dict(
        (await db_session.execute(select(Review.synthetic_review_id, Review.ingested_on))).all()
    )
    assert stamps["rev-a"] == stamps["rev-b"] == T0
    assert stamps["rev-c"] == T0 + timedelta(days=7)


async def test_a_run_started_between_two_batches_claims_only_the_earlier_one(db_session):
    """The claim rule is ingested_on < started_at; the stored instants must make that work."""
    clock = FrozenClock(T0)
    await store_reviews(db_session, [red("early")], clock=clock)
    started_at = T0 + timedelta(minutes=1)
    clock.advance(timedelta(minutes=2))
    await store_reviews(db_session, [red("late")], clock=clock)
    await db_session.commit()
    claimable = (
        (
            await db_session.execute(
                select(Review.synthetic_review_id).where(
                    Review.pulse_window_id.is_(None), Review.ingested_on < started_at
                )
            )
        )
        .scalars()
        .all()
    )
    assert claimable == ["rev-early"]


async def test_large_batches_are_looked_up_in_chunks(db_session):
    first = [red(f"r{i}") for i in range(1200)]
    await store_reviews(db_session, first)
    await db_session.commit()
    result = await store_reviews(db_session, first + [red("new")])
    assert (result.inserted, result.already_stored) == (1, 1200)
    assert await count(db_session) == 1201


async def test_empty_batch(db_session):
    result = await store_reviews(db_session, [])
    assert result.received == result.inserted == 0 and await count(db_session) == 0


async def test_the_unique_constraint_backs_up_the_check(db_session):
    await store_reviews(db_session, [red("a")])
    await db_session.commit()
    db_session.add(
        Review(synthetic_review_id="rev-x", hashed_store_id=hashed_store_id("a"), rating=1,
               text_redacted="x", review_date=date(2026, 12, 3))
    )  # fmt: skip
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_logs_and_summary_carry_counts_only(db_session, capsys, caplog):
    result = await store_reviews(db_session, [red("gp:secret-id", "PRIVATE complaint words")])
    # Our own loggers only: aiosqlite's DEBUG lines echo bound SQL parameters, and production runs at INFO.
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("src."))
    shown = capsys.readouterr().out + ours + str(result.summary())
    assert "reviews_stored" in shown
    for leaked in ("secret-id", "PRIVATE complaint words", hashed_store_id("gp:secret-id")):
        assert leaked not in shown
