"""
review_store.py — persist redacted reviews, deduplicated (plan task 2.3).

Takes the ``RedactedReview`` objects of task 2.2 and writes the new ones to the ``review`` table.
Reviews are deduplicated on ``hashed_store_id`` (the keyed HMAC of the store's review ID) **before**
any window is assigned (edge-case 2.4), so a review that shows up in two fetches, or twice in one
(page overlap, or the one-day overlap of an incremental run), can never reach two pulse windows.

Rules:

* A review that is already stored is **left exactly as it is**: its text, its ``ingested_on`` and,
  above all, its ``pulse_window_id`` do not change. The stored (redacted) version stays the record of
  truth even if the user edits the review on the Play Store (edge-case 2.5).
* New reviews are stored with ``pulse_window_id = NULL``: unclaimed until a run claims them (task 2.4).
* ``ingested_on`` is one UTC instant per call, taken from the Clock, so the claim rule
  ``ingested_on < run.started_at`` compares like with like.
* The function flushes but does **not** commit: the orchestrator owns the transaction. Reviews are
  committed on their own, before the pulse, so a blocked run leaves them stored and unclaimed.
* The unique constraint on ``hashed_store_id`` is the backstop; the weekly-loop run lock means there
  is a single writer, so the pre-check is enough in practice.

Logging carries counts only.

    stored = await store_reviews(session, redacted_reviews)
    await session.commit()
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import Clock, system_clock
from src.core.db import Review
from src.core.logging import get_logger
from src.weekly_loop.review_redactor import RedactedReview

log = get_logger(__name__)

_LOOKUP_CHUNK = 500  # stays under SQLite's 999 bound-variable limit


@dataclass(frozen=True)
class StoreResult:
    received: int
    inserted: int
    already_stored: int  # seen in an earlier run
    duplicate_in_batch: int  # twice in this batch
    ingested_on: datetime

    def summary(self) -> dict[str, Any]:
        """Counts only, safe for PIPELINE_RUN.summary and logs."""
        return {
            "received": self.received,
            "inserted": self.inserted,
            "already_stored": self.already_stored,
            "duplicate_in_batch": self.duplicate_in_batch,
        }


async def _existing_hashes(session: AsyncSession, hashes: Sequence[str]) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(hashes), _LOOKUP_CHUNK):
        chunk = hashes[i : i + _LOOKUP_CHUNK]
        rows = await session.execute(
            select(Review.hashed_store_id).where(Review.hashed_store_id.in_(chunk))
        )
        found.update(rows.scalars())
    return found


async def store_reviews(
    session: AsyncSession,
    reviews: Iterable[RedactedReview],
    *,
    clock: Clock = system_clock,
) -> StoreResult:
    batch = list(reviews)
    ingested_on = clock.now()

    unique: dict[str, RedactedReview] = {}
    in_batch = 0
    for review in batch:  # first occurrence wins
        if review.hashed_store_id in unique:
            in_batch += 1
        else:
            unique[review.hashed_store_id] = review

    existing = await _existing_hashes(session, list(unique))
    fresh = [r for h, r in unique.items() if h not in existing]
    session.add_all(
        Review(
            synthetic_review_id=r.synthetic_review_id,
            hashed_store_id=r.hashed_store_id,
            rating=r.rating,
            title=r.title,
            text_redacted=r.text_redacted,
            review_date=r.review_date,
            ingested_on=ingested_on,
            pulse_window_id=None,
        )
        for r in fresh
    )
    await session.flush()

    result = StoreResult(
        received=len(batch),
        inserted=len(fresh),
        already_stored=len(unique) - len(fresh),
        duplicate_in_batch=in_batch,
        ingested_on=ingested_on,
    )
    log.info("reviews_stored", category="review", **result.summary())
    return result
