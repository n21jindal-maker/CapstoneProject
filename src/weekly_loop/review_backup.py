"""
review_backup.py — the backup review source for when the Play Store fetch fails (plan task 2.17, risk R1).

    backup, why = await usable_backup(session, path, now)    # None + a reason code, or the backup

If the scraper still fails after its retries, the weekly loop may use ``data/reviews_backup.json``, but
only when it is **newer than the last successful fetch**. A copy of what is already stored would add
nothing, so the file is meant to come from somewhere else: ``scripts/export_reviews_backup.py`` run where
the Play Store is reachable (for example on a laptop when the CI runner's address is blocked).

* **No raw text on disk.** The file holds *redacted* reviews and the HMAC of the store ID, never the raw
  text or the store's own ID (arch §6.2: the raw review is never stored). On load the text goes through
  the redactor again anyway, so even a hand-edited file cannot put a phone number into the database.
* **Newer than the last success.** ``saved_at`` must be later than the most recent review the database
  ingested. Missing, unreadable, malformed, not newer or dated in the future: no backup (``None`` and a
  code), and the run fails closed as before.
* **Strict shape.** A version, a save time and a list of reviews with a rating of 1 to 5, a text and
  dates; nothing else is read. The review count is capped.

The run that uses it is marked ``degraded_source`` (a warning alert), so nobody mistakes it for a normal
week. Logs carry counts and codes only.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import Review
from src.core.logging import get_logger
from src.weekly_loop.review_fetcher import RawReview
from src.weekly_loop.review_redactor import RedactedReview

log = get_logger(__name__)

BACKUP_VERSION = 1
MAX_REVIEWS = 20_000
#: A save time this far ahead of the clock is a wrong clock or a doctored file, not "newer".
CLOCK_SKEW = timedelta(hours=1)


class BackupUnavailable(RuntimeError):
    """The backup cannot be used. ``code`` says why (never the file's content)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReviewBackup:
    saved_at: datetime
    reviews: tuple[RawReview, ...]

    def summary(self) -> dict[str, Any]:
        return {"saved_at": self.saved_at.isoformat(), "reviews": len(self.reviews)}


def save_backup(path: Path, reviews: Sequence[RedactedReview], saved_at: datetime) -> int:
    """Write the redacted reviews as a backup file. Returns how many were written."""
    if saved_at.tzinfo is None:
        raise ValueError("naive save time; pass an aware datetime")
    payload = {
        "version": BACKUP_VERSION,
        "saved_at": saved_at.astimezone(UTC).isoformat(),
        "reviews": [
            {
                "hashed_store_id": r.hashed_store_id,
                "rating": r.rating,
                "review_date": r.review_date.isoformat(),
                "created_at": r.created_at.astimezone(UTC).isoformat(),
                "text": r.text_redacted,
            }
            for r in reviews
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(payload["reviews"])


def _aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("naive timestamp")
    return parsed.astimezone(UTC)


def load_backup(path: Path) -> ReviewBackup:
    """Read and validate the file. Raises ``BackupUnavailable`` with a code on any problem."""
    if not path.is_file():
        raise BackupUnavailable("missing")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BackupUnavailable("unreadable") from None
    try:
        if data["version"] != BACKUP_VERSION:
            raise BackupUnavailable("unsupported_version")
        saved_at = _aware(data["saved_at"])
        rows = data["reviews"]
        if not isinstance(rows, list):
            raise BackupUnavailable("malformed")
        if len(rows) > MAX_REVIEWS:
            raise BackupUnavailable("too_large")
        reviews = []
        for row in rows:
            rating, text, hashed = row["rating"], row["text"], row["hashed_store_id"]
            if not (
                isinstance(rating, int)
                and not isinstance(rating, bool)
                and 1 <= rating <= 5
                and isinstance(text, str)
                and text.strip()
                and isinstance(hashed, str)
                and hashed
            ):
                raise BackupUnavailable("malformed")
            reviews.append(
                RawReview(
                    hashed_store_id=hashed,
                    rating=rating,
                    review_date=date.fromisoformat(row["review_date"]),
                    created_at=_aware(row["created_at"]),
                    content=text,
                )
            )
    except BackupUnavailable:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BackupUnavailable("malformed") from None
    return ReviewBackup(saved_at, tuple(reviews))


async def last_ingested(session: AsyncSession) -> datetime | None:
    """When the database last stored a review: the time of the last successful fetch."""
    return (await session.execute(select(func.max(Review.ingested_on)))).scalar_one_or_none()


async def usable_backup(
    session: AsyncSession, path: Path, now: datetime
) -> tuple[ReviewBackup | None, str]:
    """The backup if it may be used now, else ``None`` and the reason code."""
    try:
        backup = load_backup(path)
    except BackupUnavailable as exc:
        log.warning("review_backup_unavailable", category="weekly_loop", reason=exc.code)
        return None, exc.code
    if not backup.reviews:
        return None, "empty"
    if backup.saved_at > now + CLOCK_SKEW:
        return None, "saved_in_the_future"
    last = await last_ingested(session)
    if last is not None and backup.saved_at <= last:
        log.warning("review_backup_unavailable", category="weekly_loop", reason="not_newer")
        return None, "not_newer"
    log.info("review_backup_used", category="weekly_loop", **backup.summary())
    return backup, "used"
