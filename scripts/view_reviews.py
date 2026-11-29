#!/usr/bin/env python
"""
view_reviews.py — look at stored (redacted) reviews. Read-only.

    python scripts/view_reviews.py                       # 25 newest from data/reviews_preview.db
    python scripts/view_reviews.py --rating 1 --limit 10
    python scripts/view_reviews.py --search "exit load" --min-words 8
    python scripts/view_reviews.py --db data/groww_loop.db   # the app database

Shows the synthetic ID, IST review date, rating, whether a pulse window has claimed it, and the
redacted text. Raw store IDs are never stored, so none can be shown.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import textwrap
from pathlib import Path

os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", type=Path, default=Path("data/reviews_preview.db"))
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--rating", type=int, choices=range(1, 6))
    ap.add_argument("--search", help="case-insensitive text to look for")
    ap.add_argument("--min-words", type=int, default=0)
    ap.add_argument("--full", action="store_true", help="do not wrap or cut long text")
    args = ap.parse_args()
    if not args.db.exists():
        print(f"{args.db} does not exist. Run scripts/ingest_reviews.py first.")
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    con = sqlite3.connect(f"file:{args.db.as_posix()}?mode=ro", uri=True)
    total, claimed, lo, hi = con.execute(
        "select count(*), count(pulse_window_id), min(review_date), max(review_date) from review"
    ).fetchone()
    spread = dict(
        con.execute("select rating, count(*) from review group by rating order by rating")
    )
    print(f"{total} reviews, {claimed} claimed by a window, {lo} to {hi}. Ratings: {spread}\n")

    where, params = ["1=1"], []
    if args.rating:
        where.append("rating = ?")
        params.append(args.rating)
    if args.search:
        where.append("lower(text_redacted) like ?")
        params.append(f"%{args.search.lower()}%")
    rows = con.execute(
        f"select synthetic_review_id, review_date, rating, pulse_window_id, text_redacted from review "
        f"where {' and '.join(where)} order by ingested_on desc, review_date desc",
        params,
    ).fetchall()
    rows = [r for r in rows if len(r[4].split()) >= args.min_words]
    for rid, day, rating, window, text in rows[: args.limit]:
        head = f"{day}  {'*' * rating:<5}  {rid}  {'claimed' if window else 'unclaimed'}"
        body = text if args.full else textwrap.shorten(text, 220, placeholder=" ...")
        print(head)
        print(textwrap.indent(textwrap.fill(body, 100) if not args.full else body, "    "))
        print()
    print(f"showing {min(len(rows), args.limit)} of {len(rows)} matching")
    return 0


if __name__ == "__main__":
    sys.exit(main())
