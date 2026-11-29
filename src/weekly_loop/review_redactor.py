"""
review_redactor.py — turn fetched reviews into PII-free reviews (plan task 2.2).

Takes the ``RawReview`` objects of task 2.1 and returns ``RedactedReview`` objects that are safe to
store, log and send to a model:

* the text goes through the shared PII module (``src.core.pii``), in place, so a complaint that
  carries a phone number keeps its complaint ("my number is [PHONE-REDACTED], why was I
  charged?" — edge-case 2.3);
* the review gets a synthetic ID, ``rev-`` + a random UUID4, unrelated to anything the store knows;
* the keyed HMAC of the store's review ID (computed in 2.1) is carried as ``hashed_store_id`` for
  deduplication (task 2.3);
* username, image and device fields never get here: the fetcher already dropped them.

Two defensive rules: a review with no words left after redaction (only placeholders, emoji or
punctuation) has no complaint to classify, so it is dropped and counted; and the output is re-scanned, so a review that still
trips a PII pattern is dropped rather than stored.

Logging carries counts only: how many reviews, how many had PII, how many redactions, by type. It
never carries text or IDs.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from src.core.logging import get_logger
from src.core.pii import PIIRedactor, pii_redactor
from src.weekly_loop.review_fetcher import RawReview

log = get_logger(__name__)

SYNTHETIC_PREFIX = "rev-"
_PLACEHOLDER_RE = re.compile(r"\[[A-Z]+-REDACTED\]")


def new_synthetic_id() -> str:
    return f"{SYNTHETIC_PREFIX}{uuid.uuid4()}"


@dataclass(frozen=True)
class RedactedReview:
    """A review that is safe to persist: no raw store ID, no identity, redacted text."""

    synthetic_review_id: str
    hashed_store_id: str
    rating: int
    text_redacted: str
    review_date: date  # IST calendar date
    created_at: datetime  # UTC instant (kept for window claims and tie-breaks)
    title: None = None  # Play Store reviews have no title (arch §6.2)


@dataclass(frozen=True)
class RedactionStats:
    reviews_in: int = 0
    reviews_out: int = 0
    reviews_with_pii: int = 0
    redactions: int = 0
    by_type: dict[str, int] = field(default_factory=dict)  # reviews affected per PII type
    dropped_no_text: int = (
        0  # no words left: only placeholders, emoji or punctuation (nothing to classify)
    )
    dropped_residual_pii: int = 0  # still matched a pattern after redaction

    def summary(self) -> dict[str, Any]:
        """Counts only, safe for PIPELINE_RUN.summary and logs."""
        return {
            "reviews_in": self.reviews_in,
            "reviews_out": self.reviews_out,
            "reviews_with_pii": self.reviews_with_pii,
            "redactions": self.redactions,
            "by_type": dict(sorted(self.by_type.items())),
            "dropped_no_text": self.dropped_no_text,
            "dropped_residual_pii": self.dropped_residual_pii,
        }


def _has_content(text: str) -> bool:
    """True if anything other than placeholders and punctuation is left."""
    return any(ch.isalnum() for ch in _PLACEHOLDER_RE.sub(" ", text))


def redact_reviews(
    reviews: Iterable[RawReview],
    *,
    redactor: PIIRedactor | None = None,
    id_factory: Callable[[], str] = new_synthetic_id,
) -> tuple[list[RedactedReview], RedactionStats]:
    redactor = redactor or pii_redactor
    out: list[RedactedReview] = []
    by_type: Counter[str] = Counter()
    n_in = with_pii = redactions = only_pii = residual = 0

    for raw in reviews:
        n_in += 1
        result = redactor.redact(raw.content)
        if result.redaction_count:
            with_pii += 1
            redactions += result.redaction_count
            by_type.update(result.flags)
        text = result.text.strip()
        if not _has_content(text):
            only_pii += 1
            continue
        if redactor.contains_pii(text):
            residual += 1
            continue
        out.append(
            RedactedReview(
                synthetic_review_id=id_factory(),
                hashed_store_id=raw.hashed_store_id,
                rating=raw.rating,
                text_redacted=text,
                review_date=raw.review_date,
                created_at=raw.created_at,
            )
        )

    stats = RedactionStats(
        reviews_in=n_in,
        reviews_out=len(out),
        reviews_with_pii=with_pii,
        redactions=redactions,
        by_type=dict(by_type),
        dropped_no_text=only_pii,
        dropped_residual_pii=residual,
    )
    log.info("reviews_redacted", category="review", **stats.summary())
    return out, stats
