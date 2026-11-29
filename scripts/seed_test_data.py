#!/usr/bin/env python
"""
seed_test_data.py — Seed fixtures for development and demo runs.

Populates the database with:
  - 5 sample redacted reviews
  - 1 sample pulse window
  - 3 sample questions
  - 1 sample fee explainer (canonical)

Run after setup_db.py:
    python scripts/seed_test_data.py
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.config import settings
from src.core.db import (
    AsyncSessionLocal,
    FeeExplainer,
    PulseWindow,
    Question,
    Review,
)
from src.core.hashing import hashed_store_id
from src.core.logging import configure_logging, get_logger

configure_logging(settings.log_level)
log = get_logger("scripts.seed_test_data")


def _hash(s: str) -> str:
    return hashed_store_id(s)


SAMPLE_REVIEWS = [
    {
        "synthetic_review_id": "rev-seed-001",
        "hashed_store_id": _hash("store-id-001"),
        "rating": 2,
        "title": "Exit load not explained",
        "text_redacted": "I was charged 1% exit load after redeeming before 1 year. The app never told me this would happen.",
        "review_date": date.today() - timedelta(days=5),
    },
    {
        "synthetic_review_id": "rev-seed-002",
        "hashed_store_id": _hash("store-id-002"),
        "rating": 1,
        "title": "SIP double debit",
        "text_redacted": "My SIP was debited twice this month from my bank account. No one has responded.",
        "review_date": date.today() - timedelta(days=3),
    },
    {
        "synthetic_review_id": "rev-seed-003",
        "hashed_store_id": _hash("store-id-003"),
        "rating": 3,
        "title": "Cannot download statement",
        "text_redacted": "Trying to download capital gains statement for ITR filing but app shows error.",
        "review_date": date.today() - timedelta(days=1),
    },
    {
        "synthetic_review_id": "rev-seed-004",
        "hashed_store_id": _hash("store-id-004"),
        "rating": 2,
        "title": "ELSS lock-in confusion",
        "text_redacted": "I invested in ELSS fund for tax saving but cannot redeem after 1 year. Thought lock-in is 1 year.",
        "review_date": date.today() - timedelta(days=4),
    },
    {
        "synthetic_review_id": "rev-seed-005",
        "hashed_store_id": _hash("store-id-005"),
        "rating": 4,
        "title": "Good app, expense ratio query",
        "text_redacted": "Overall good experience. Would like clearer explanation of how expense ratio is calculated.",
        "review_date": date.today() - timedelta(days=2),
    },
]

SAMPLE_QUESTIONS = [
    {
        "question_id": "q-seed-001",
        "text_redacted": "What is the exit load for HDFC Mid Cap Fund?",
        "status": "pending",
    },
    {
        "question_id": "q-seed-002",
        "text_redacted": "How long is the lock-in period for HDFC ELSS Tax Saver Fund?",
        "status": "pending",
    },
    {
        "question_id": "q-seed-003",
        "text_redacted": "What is the expense ratio of HDFC Large Cap Fund?",
        "status": "pending",
    },
]

SAMPLE_EXPLAINER = {
    "explainer_id": "exp-seed-001",
    "fee_topic": "exit_load",
    "content": (
        "• Exit load is charged when you redeem mutual fund units before a specified holding period.\n"
        "• For HDFC Mid Cap Fund: 1% exit load applies if redeemed within 1 year of allotment.\n"
        "• After 1 year, no exit load is charged.\n"
        "• Exit load is deducted from the redemption amount before crediting to your account.\n"
        "• Exit load does not apply to SIP instalments older than the exit load period.\n"
        "• Check the scheme information document for the exact exit load structure."
    ),
    "bullet_count": 6,
    "source_link_1": "https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
    "source_link_2": "https://groww.in/mutual-funds/hdfc-small-cap-fund-direct-growth",
    "last_checked": date.today(),
    "is_canonical": True,
    "reuse_count": 0,
}


async def seed() -> None:
    log.info("seed_start")

    async with AsyncSessionLocal() as session:
        # Pulse window
        window = PulseWindow(
            pulse_window_id="pw-seed-001",
            window_start=datetime.now(UTC) - timedelta(days=7),
            window_end=datetime.now(UTC),
            is_manual=False,
        )
        session.add(window)
        await session.flush()

        # Reviews
        for rev_data in SAMPLE_REVIEWS:
            existing = await session.get(Review, rev_data["synthetic_review_id"])
            if existing is None:
                rev = Review(**rev_data, pulse_window_id="pw-seed-001")
                session.add(rev)

        # Questions
        for q_data in SAMPLE_QUESTIONS:
            existing = await session.get(Question, q_data["question_id"])
            if existing is None:
                session.add(Question(**q_data))

        # Fee explainer
        existing = await session.get(FeeExplainer, SAMPLE_EXPLAINER["explainer_id"])
        if existing is None:
            session.add(FeeExplainer(**SAMPLE_EXPLAINER))

        await session.commit()

    log.info(
        "seed_complete",
        reviews=len(SAMPLE_REVIEWS),
        questions=len(SAMPLE_QUESTIONS),
        explainers=1,
    )


if __name__ == "__main__":
    asyncio.run(seed())
