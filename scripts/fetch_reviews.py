#!/usr/bin/env python
"""
fetch_reviews.py — try the Play Store review fetcher against the live listing (task 2.1).

Dry run: nothing is stored. Prints counts, the rating spread and the date range, never review
text. Public, logged-out data only.

    python scripts/fetch_reviews.py            # last 3 days
    python scripts/fetch_reviews.py --days 14
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.clock import system_clock  # noqa: E402
from src.weekly_loop.review_fetcher import ReviewFetcher, ReviewFetchError  # noqa: E402


async def main(days: int) -> int:
    cutoff = system_clock.now() - timedelta(days=days)
    try:
        result = await ReviewFetcher().fetch_since(cutoff, "incremental")
    except ReviewFetchError as exc:
        print(f"Fetch failed: {exc}")
        return 1
    print(json.dumps(result.summary(), indent=2))
    if result.reviews:
        ratings = Counter(r.rating for r in result.reviews)
        print("ratings:", {k: ratings[k] for k in sorted(ratings)})
        print(
            "review dates (IST):",
            result.reviews[-1].review_date,
            "to",
            result.reviews[0].review_date,
        )
        words = sorted(len(r.content.split()) for r in result.reviews)
        print(f"words per review: median {words[len(words) // 2]}, max {words[-1]}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--days", type=int, default=3)
    sys.exit(asyncio.run(main(ap.parse_args().days)))
