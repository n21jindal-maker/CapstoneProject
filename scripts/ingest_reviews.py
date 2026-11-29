#!/usr/bin/env python
"""
ingest_reviews.py — fetch, redact and store Play Store reviews into a PREVIEW database (2.1-2.3).

Runs the real fetcher, redactor and store, but into its own SQLite file (default
data/reviews_preview.db), never the app database. That matters: the app's first run backfills
`review_backfill_weeks`, and a partial ingest into the real database would shorten it.
Look at the result with scripts/view_reviews.py.

    python scripts/ingest_reviews.py --days 14
    python scripts/ingest_reviews.py --days 14 --db data/other.db
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from src.core.clock import system_clock  # noqa: E402
from src.core.db import Base  # noqa: E402
from src.weekly_loop.review_fetcher import ReviewFetcher, ReviewFetchError  # noqa: E402
from src.weekly_loop.review_redactor import redact_reviews  # noqa: E402
from src.weekly_loop.review_store import store_reviews  # noqa: E402


async def main(days: int, db: Path) -> int:
    db.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        fetched = await ReviewFetcher().fetch_since(
            system_clock.now() - timedelta(days=days), "incremental"
        )
    except ReviewFetchError as exc:
        print(f"Fetch failed: {exc}")
        return 1
    redacted, rstats = redact_reviews(fetched.reviews)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        stored = await store_reviews(session, redacted)
        await session.commit()
    await engine.dispose()
    print(
        json.dumps(
            {"fetch": fetched.summary(), "redact": rstats.summary(), "store": stored.summary()},
            indent=2,
        )
    )
    print(f"\nStored in {db}. View with: python scripts/view_reviews.py --db {db}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--db", type=Path, default=Path("data/reviews_preview.db"))
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.days, args.db)))
