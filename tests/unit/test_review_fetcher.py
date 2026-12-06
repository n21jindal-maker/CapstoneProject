"""
Review fetcher (task 2.1): cutoff rules, paging and stop, field handling, retries.
Uses an injected fake scraper: no network.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from src.core.clock import FrozenClock
from src.core.db import Review
from src.core.hashing import hashed_store_id
from src.weekly_loop.review_fetcher import (
    PAGE_SIZE,
    RawReview,
    ReviewFetcher,
    ReviewFetchError,
    compute_cutoff,
)

NOW = datetime(2026, 12, 7, 3, 30, tzinfo=UTC)  # Monday 09:00 IST


def row(rid: str, when: datetime | None, content: str | None = "great app", score: int = 5):
    at = when
    base = {
        "reviewId": rid,
        "content": content,
        "score": score,
        "at": at,
        # identity, device and reply fields the fetcher must never copy
        "userName": "Asha Verma",
        "userImage": "https://play-lh.googleusercontent.com/a/photo",
        "thumbsUpCount": 7,
        "reviewCreatedVersion": "9.1.2",
        "appVersion": "9.1.2",
        "replyContent": "Thanks, write to help@groww.in",
        "repliedAt": at,
    }
    return base


class FakeScraper:
    """Serves pre-baked pages, newest first; records every call."""

    def __init__(self, *pages: list[dict], fail_first: int = 0):
        self.pages = list(pages)
        self.calls: list[dict] = []
        self.fail_first = fail_first

    def __call__(self, app_id, **kwargs):
        self.calls.append({"app_id": app_id, **kwargs})
        if self.fail_first > 0:
            self.fail_first -= 1
            raise ConnectionError("boom: https://play.google.com/?token=SECRET")
        token = kwargs.get("continuation_token")
        index = 0 if token is None else int(token.split("-")[1])
        page = self.pages[index] if index < len(self.pages) else []
        more = index + 1 < len(self.pages)
        return page, (f"token-{index + 1}" if more else None)


async def _no_sleep(_seconds: float) -> None:
    return None


def fetcher(scraper, **kw):
    return ReviewFetcher(scraper=scraper, clock=FrozenClock(NOW), sleep=_no_sleep, **kw)


def aware(**delta) -> datetime:
    return NOW - timedelta(**delta)


class TestCutoff:
    def test_first_run_backfills_the_configured_weeks(self):
        mode, cutoff = compute_cutoff(None, NOW, 10)
        assert mode == "backfill" and cutoff == NOW - timedelta(weeks=10)

    def test_later_runs_start_one_day_before_the_latest_stored_review(self):
        mode, cutoff = compute_cutoff(date(2026, 12, 3), NOW, 10)
        # start of 2 Dec in IST = 1 Dec 18:30 UTC
        assert mode == "incremental" and cutoff == datetime(2026, 12, 1, 18, 30, tzinfo=UTC)

    async def test_fetch_reads_the_latest_stored_date_from_the_database(self, db_session):
        db_session.add(
            Review(
                hashed_store_id="h1", rating=4, text_redacted="ok", review_date=date(2026, 12, 3)
            )
        )
        await db_session.commit()
        # A live app's newest page is never empty: here it holds only a very old review.
        result = await fetcher(FakeScraper([row("old", aware(days=400))])).fetch(db_session)
        assert result.mode == "incremental"
        assert result.cutoff == datetime(2026, 12, 1, 18, 30, tzinfo=UTC)

    async def test_empty_store_means_backfill(self, db_session):
        old = [row("old", aware(days=400))]
        result = await fetcher(FakeScraper(old), backfill_weeks=8).fetch(db_session)
        assert result.mode == "backfill" and result.cutoff == NOW - timedelta(weeks=8)

    def test_backfill_weeks_setting_is_limited_to_8_to_12(self):
        from pydantic import ValidationError

        from src.core.config import Settings

        for bad in (7, 13):
            with pytest.raises(ValidationError):
                Settings(review_backfill_weeks=bad)
        assert Settings(review_backfill_weeks=12).review_backfill_weeks == 12


class TestPaging:
    async def test_asks_for_the_groww_listing_in_english_india(self):
        scraper = FakeScraper([row("r1", aware(days=1))])
        await fetcher(scraper).fetch_since(aware(days=10))
        call = scraper.calls[0]
        assert call["app_id"] == "com.nextbillion.groww"
        assert (call["lang"], call["country"], call["count"]) == ("en", "in", PAGE_SIZE)
        assert call["continuation_token"] is None

    async def test_follows_continuation_tokens_and_stops_past_the_cutoff(self):
        page1 = [row("a", aware(days=1)), row("b", aware(days=2))]
        page2 = [row("c", aware(days=3)), row("old", aware(days=40))]  # reaches past the cutoff
        page3 = [row("never-fetched", aware(days=50))]
        scraper = FakeScraper(page1, page2, page3)
        result = await fetcher(scraper).fetch_since(aware(days=10))
        assert len(scraper.calls) == 2 and scraper.calls[1]["continuation_token"] == "token-1"
        assert [r.hashed_store_id for r in result.reviews] == [
            hashed_store_id(i) for i in ("a", "b", "c")
        ]  # newest first, "old" excluded
        assert result.pages == 2

    async def test_stops_when_there_is_no_next_token(self):
        scraper = FakeScraper([row("a", aware(days=1))])
        result = await fetcher(scraper).fetch_since(aware(days=10))
        assert len(scraper.calls) == 1 and len(result.reviews) == 1

    async def test_page_cap_guards_a_runaway(self):
        pages = [[row(f"r{i}", aware(days=1, minutes=i))] for i in range(10)]
        result = await fetcher(FakeScraper(*pages), max_pages=3).fetch_since(aware(days=10))
        assert result.pages == 3

    async def test_a_review_exactly_at_the_cutoff_is_kept(self):
        at = aware(days=5)
        result = await fetcher(FakeScraper([row("edge", at)])).fetch_since(at)
        assert len(result.reviews) == 1


class TestFieldHandling:
    async def test_only_four_fields_survive_and_the_raw_id_is_hashed(self):
        scraper = FakeScraper([row("gp:AOqpTOE-raw-id", aware(hours=3), "Loved it", 4)])
        (review,) = (await fetcher(scraper).fetch_since(aware(days=1))).reviews
        assert isinstance(review, RawReview)
        assert review.hashed_store_id == hashed_store_id("gp:AOqpTOE-raw-id")
        assert (review.rating, review.content, review.title) == (4, "Loved it", None)
        everything = repr(review) + str(vars(review))
        for dropped in ("Asha", "play-lh", "9.1.2", "help@groww.in", "AOqpTOE-raw-id"):
            assert dropped not in everything.replace(review.content, "")
        assert not hasattr(review, "user_name") and not hasattr(review, "reply")

    async def test_text_is_not_printed_by_repr(self):
        scraper = FakeScraper([row("r", aware(hours=1), "my PAN is ABCDE1234F")])
        (review,) = (await fetcher(scraper).fetch_since(aware(days=1))).reviews
        assert "ABCDE1234F" not in repr(review)

    async def test_review_date_is_the_ist_calendar_date(self):
        # 20:00 UTC on 3 Dec is 01:30 on 4 Dec in India
        at = datetime(2026, 12, 3, 20, 0, tzinfo=UTC)
        (review,) = (await fetcher(FakeScraper([row("r", at)])).fetch_since(aware(days=10))).reviews
        assert review.review_date == date(2026, 12, 4)
        assert review.created_at == at

    async def test_naive_scraper_timestamps_become_utc_instants(self):
        naive = datetime(2026, 12, 6, 12, 0)
        (review,) = (
            await fetcher(FakeScraper([row("r", naive)])).fetch_since(aware(days=10))
        ).reviews
        assert review.created_at.tzinfo is not None
        assert review.created_at == naive.astimezone().astimezone(UTC)

    async def test_rating_only_malformed_and_repeated_rows_are_counted_not_kept(self):
        t = aware(hours=2)
        page = [
            row("ok", t),
            row("blank", t, content="   "),
            row("none", t, content=None),
            row("zero", t, score=0),
            row("six", t, score=6),
            row("", t),
            row("nodate", None),
            row("ok", t),  # the same review again
        ]
        result = await fetcher(FakeScraper(page)).fetch_since(aware(days=1))
        assert [r.hashed_store_id for r in result.reviews] == [hashed_store_id("ok")]
        assert (result.skipped_empty, result.skipped_invalid, result.duplicates) == (2, 4, 1)

    async def test_summary_has_counts_and_no_review_data(self):
        result = await fetcher(FakeScraper([row("r", aware(hours=1), "secret text")])).fetch_since(
            aware(days=1)
        )
        summary = result.summary()
        assert summary["fetched"] == 1 and "secret text" not in str(summary)


class TestRetries:
    async def test_transient_failure_is_retried_with_backoff(self):
        waits: list[float] = []

        async def sleep(s: float) -> None:
            waits.append(s)

        scraper = FakeScraper([row("r", aware(hours=1))], fail_first=2)
        f = ReviewFetcher(scraper=scraper, clock=FrozenClock(NOW), sleep=sleep, backoff_seconds=2.0)
        result = await f.fetch_since(aware(days=1))
        assert len(result.reviews) == 1 and len(scraper.calls) == 3
        assert waits == [2.0, 4.0]

    async def test_persistent_failure_raises_without_leaking_the_error_text(self, capsys):
        scraper = FakeScraper(fail_first=99)
        with pytest.raises(ReviewFetchError) as err:
            await fetcher(scraper, max_attempts=3).fetch_since(aware(days=1))
        assert len(scraper.calls) == 3
        assert "SECRET" not in str(err.value) and "ConnectionError" in str(err.value)
        assert err.value.__cause__ is None  # the library exception (and its text) is not chained
        assert "SECRET" not in capsys.readouterr().out


class TestEmptyFirstPage:
    """An empty newest page is a broken scraper, not a quiet week (found live while building 2.16/2.17)."""

    async def test_an_empty_first_page_is_a_fetch_failure(self):
        fetcher = ReviewFetcher(
            scraper=lambda app_id, **kw: ([], None), sleep=_no_sleep, backoff_seconds=0
        )
        with pytest.raises(ReviewFetchError, match="no reviews at all"):
            await fetcher.fetch_since(datetime(2026, 11, 1, tzinfo=UTC))

    async def test_a_quiet_week_is_not_a_failure(self):
        """Older reviews on the newest page: nothing is new, and that is a normal result."""
        old = {
            "reviewId": "old-1",
            "content": "an old but real review",
            "score": 4,
            "at": datetime(2026, 10, 1),
        }
        fetcher = ReviewFetcher(
            scraper=lambda app_id, **kw: ([old], None), sleep=_no_sleep, backoff_seconds=0
        )
        result = await fetcher.fetch_since(datetime(2026, 11, 1, tzinfo=UTC))
        assert result.reviews == () and result.pages == 1
