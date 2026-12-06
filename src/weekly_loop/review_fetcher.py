"""
review_fetcher.py — Play Store review fetcher for the weekly loop (plan task 2.1).

Fetches public, logged-out reviews of the Groww app with ``google-play-scraper``, newest first,
in pages of 200 with continuation tokens, and stops once a page's oldest review is older than
the cutoff (arch §6.2 "Review fetching").

* **Cutoff.** First run (nothing stored): run time minus ``review_backfill_weeks``. Later runs:
  latest stored ``review_date`` minus one day. Deduplication (task 2.3) absorbs the overlap.
* **Field handling.** Only four scraper fields are read: ``reviewId`` (hashed with the keyed HMAC
  at once; the raw ID never leaves this module), ``content``, ``score`` and ``at``. User name,
  user image, thumbs-up count, versions and the developer reply are never copied, so they cannot
  reach storage or a log. ``title`` stays ``None``: Play Store reviews have none.
* **Raw text.** ``content`` is not yet redacted. ``RawReview.content`` is excluded from ``repr``
  so an accidental log or traceback cannot print it; task 2.2 redacts it before anything stores it.
* **Failure.** Transient errors are retried with backoff; after that ``ReviewFetchError`` is raised
  and the orchestrator (2.12) decides what to do (the backup fallback is task 2.17).

    result = await ReviewFetcher().fetch(session)
    for review in result.reviews: ...
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import IST, Clock, system_clock
from src.core.config import settings
from src.core.db import Review
from src.core.hashing import hashed_store_id
from src.core.logging import get_logger

log = get_logger(__name__)

PAGE_SIZE = 200
MAX_PAGES = 250  # 50,000 reviews: a runaway guard, far above any 8-12 week window
LANG = "en"
COUNTRY = "in"
FETCH_FAILED_CODE = "review_fetch_failed"

Mode = Literal["backfill", "incremental"]
# (app_id, *, lang, country, count, continuation_token) -> (raw reviews, next token or None)
Scraper = Callable[..., tuple[list[dict[str, Any]], Any]]
Sleeper = Callable[[float], Awaitable[None]]


class ReviewFetchError(RuntimeError):
    """The scraper still failed after every retry. Carries no review data."""


@dataclass(frozen=True)
class RawReview:
    """One review as fetched: identity dropped, text **not yet** redacted."""

    hashed_store_id: str
    rating: int
    review_date: date  # IST calendar date of the review
    created_at: datetime  # UTC instant, for the cutoff
    content: str = field(repr=False)
    title: None = None  # Play Store reviews have no title (arch §6.2: a known gap)


@dataclass(frozen=True)
class ReviewFetchResult:
    reviews: tuple[RawReview, ...]
    mode: Mode
    cutoff: datetime
    pages: int
    skipped_empty: int = 0  # rating-only reviews: nothing to classify
    skipped_invalid: int = 0  # malformed rows (no id, date or a rating outside 1-5)
    duplicates: int = 0  # the same review seen on two pages

    def summary(self) -> dict[str, Any]:
        """Counts only, safe for PIPELINE_RUN.summary and logs."""
        return {
            "mode": self.mode,
            "cutoff": self.cutoff.isoformat(),
            "pages": self.pages,
            "fetched": len(self.reviews),
            "skipped_empty": self.skipped_empty,
            "skipped_invalid": self.skipped_invalid,
            "duplicates": self.duplicates,
        }


def _default_scraper(app_id: str, **kwargs: Any) -> tuple[list[dict[str, Any]], Any]:
    from google_play_scraper import Sort, reviews  # local import: heavy, and tests inject a fake

    return reviews(app_id, sort=Sort.NEWEST, **kwargs)


def _to_utc(at: datetime) -> datetime:
    """The scraper returns a naive local-time datetime; make it an aware UTC instant."""
    return at.astimezone(UTC) if at.tzinfo else at.astimezone().astimezone(UTC)


def compute_cutoff(
    latest_review_date: date | None, now: datetime, backfill_weeks: int
) -> tuple[Mode, datetime]:
    """First run: now - backfill weeks. Later runs: the start of (latest stored review date - 1 day) IST."""
    if latest_review_date is None:
        return "backfill", now - timedelta(weeks=backfill_weeks)
    start = datetime.combine(latest_review_date - timedelta(days=1), time.min, tzinfo=IST)
    return "incremental", start.astimezone(UTC)


async def latest_review_date(session: AsyncSession) -> date | None:
    return (await session.execute(select(func.max(Review.review_date)))).scalar_one_or_none()


class ReviewFetcher:
    def __init__(
        self,
        *,
        scraper: Scraper | None = None,
        clock: Clock = system_clock,
        app_id: str | None = None,
        backfill_weeks: int | None = None,
        max_attempts: int = 3,
        backoff_seconds: float = 2.0,
        page_delay_seconds: float = 1.0,
        max_pages: int = MAX_PAGES,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        self._scraper = scraper or _default_scraper
        self._clock = clock
        self._app_id = app_id or settings.play_store_app_id
        self._weeks = settings.review_backfill_weeks if backfill_weeks is None else backfill_weeks
        self._max_attempts = max_attempts
        self._backoff = backoff_seconds
        self._page_delay = page_delay_seconds
        self._max_pages = max_pages
        self._sleep = sleep

    async def fetch(self, session: AsyncSession) -> ReviewFetchResult:
        """Fetch everything newer than the cutoff (the cutoff comes from what is already stored)."""
        mode, cutoff = compute_cutoff(
            await latest_review_date(session), self._clock.now(), self._weeks
        )
        return await self.fetch_since(cutoff, mode)

    async def fetch_since(self, cutoff: datetime, mode: Mode = "incremental") -> ReviewFetchResult:
        kept: dict[str, RawReview] = {}
        empty = invalid = dupes = pages = 0
        token: Any = None
        while pages < self._max_pages:
            raw, token = await self._page(token)
            pages += 1
            if pages == 1 and not raw:
                # The newest page of a live app is never empty, even in a week with nothing new (it then
                # holds older reviews). An empty first page means a blocked scraper or the wrong app, and
                # reading it as "no new reviews" would publish a false quiet pulse (task 2.16).
                raise ReviewFetchError("the Play Store returned no reviews at all")
            oldest: datetime | None = None
            for row in raw:
                review = self._convert(row)
                if review is None:
                    invalid += 1
                    continue
                oldest = min(oldest, review.created_at) if oldest else review.created_at
                if review.created_at < cutoff:
                    continue
                if not review.content.strip():
                    empty += 1
                elif review.hashed_store_id in kept:
                    dupes += 1
                else:
                    kept[review.hashed_store_id] = review
            # Newest first: once a page reaches back past the cutoff there is nothing newer left.
            if token is None or not raw or (oldest is not None and oldest < cutoff):
                break
            await self._sleep(self._page_delay)
        else:
            log.warning("review_fetch_page_cap", category="review", pages=pages)

        result = ReviewFetchResult(
            reviews=tuple(sorted(kept.values(), key=lambda r: r.created_at, reverse=True)),
            mode=mode,
            cutoff=cutoff,
            pages=pages,
            skipped_empty=empty,
            skipped_invalid=invalid,
            duplicates=dupes,
        )
        log.info("reviews_fetched", category="review", **result.summary())
        return result

    async def _page(self, token: Any) -> tuple[list[dict[str, Any]], Any]:
        """One scraper page, retried with exponential backoff. The error text is not logged:
        a library exception can quote the request, and we keep logs free of anything but counts."""
        for attempt in range(1, self._max_attempts + 1):
            try:
                return await asyncio.to_thread(
                    self._scraper,
                    self._app_id,
                    lang=LANG,
                    country=COUNTRY,
                    count=PAGE_SIZE,
                    continuation_token=token,
                )
            except Exception as exc:  # noqa: BLE001 - the scraper raises many unrelated types
                log.warning(
                    FETCH_FAILED_CODE,
                    category="review",
                    attempt=attempt,
                    max_attempts=self._max_attempts,
                    error_type=type(exc).__name__,
                )
                if attempt == self._max_attempts:
                    raise ReviewFetchError(
                        f"Play Store fetch failed after {attempt} attempts ({type(exc).__name__})"
                    ) from None
                await self._sleep(self._backoff * 2 ** (attempt - 1))
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _convert(row: dict[str, Any]) -> RawReview | None:
        """Pick the four fields we use. Everything else in *row* is ignored, never copied."""
        review_id, content, score, at = (row.get(k) for k in ("reviewId", "content", "score", "at"))
        if not review_id or not isinstance(at, datetime):
            return None
        if not isinstance(score, int) or isinstance(score, bool) or not 1 <= score <= 5:
            return None
        created = _to_utc(at)
        return RawReview(
            hashed_store_id=hashed_store_id(str(review_id)),
            rating=score,
            review_date=created.astimezone(IST).date(),
            created_at=created,
            content=content if isinstance(content, str) else "",
        )
