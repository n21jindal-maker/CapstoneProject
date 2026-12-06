#!/usr/bin/env python
"""
export_reviews_backup.py — write data/reviews_backup.json from the live Play Store (plan task 2.17).

The weekly loop falls back to this file when the Play Store cannot be reached from where it runs (for
example when a CI runner's address is blocked), but only if the file is newer than the last successful
fetch. Run this where the Play Store works, then put the file next to the app's data folder.

The file holds REDACTED reviews and the HMAC of the store ID, never the raw text or the store's own ID, so
it needs the same HASH_SECRET as the app (otherwise its dedup hashes would not match). It is gitignored:
review text is not published by accident; force-add it on purpose if a CI runner is to use it.

    python scripts/export_reviews_backup.py --days 14
    python scripts/export_reviews_backup.py --days 14 --out data/reviews_backup.json
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.clock import system_clock  # noqa: E402
from src.core.config import settings  # noqa: E402
from src.weekly_loop.review_backup import save_backup  # noqa: E402
from src.weekly_loop.review_fetcher import ReviewFetcher, ReviewFetchError  # noqa: E402
from src.weekly_loop.review_redactor import redact_reviews  # noqa: E402


async def main(days: int, out: Path) -> int:
    now = system_clock.now()
    try:
        fetched = await ReviewFetcher().fetch_since(now - timedelta(days=days), "incremental")
    except ReviewFetchError as exc:
        print(f"Fetch failed: {exc}")
        return 1
    redacted, stats = redact_reviews(fetched.reviews)
    written = save_backup(out, redacted, now)
    print(f"Saved {written} redacted reviews ({fetched.summary()['fetched']} fetched) to {out}")
    print(f"Redaction: {stats.summary()}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--days", type=int, default=14, help="how far back to fetch")
    ap.add_argument("--out", type=Path, default=Path(settings.reviews_backup_path))
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.days, args.out)))
