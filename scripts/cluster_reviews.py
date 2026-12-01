#!/usr/bin/env python
"""
cluster_reviews.py — classify stored reviews into the taxonomy with the real model (task 2.5).

Reads the reviews in a preview database (default data/reviews_preview.db, filled by
scripts/ingest_reviews.py), labels them with taxonomy v2, prints how they spread over the themes and
a few examples of each. Labels are saved per review, so a second run asks the model only about new
reviews, and a run stopped by the rate limit resumes where it stopped.

    python scripts/cluster_reviews.py
    python scripts/cluster_reviews.py --limit 100 --examples 5

Uses the configured chat model (openai/gpt-oss-120b on Groq by default) and counts against its limits.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import textwrap
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from src.core.db import Base, Review  # noqa: E402
from src.core.taxonomy import taxonomy  # noqa: E402
from src.weekly_loop.clusterer import ReviewClusterer  # noqa: E402


async def main(db: Path, limit: int | None, examples: int) -> int:
    if not db.exists():
        print(f"{db} does not exist. Run scripts/ingest_reviews.py first.")
        return 1
    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        query = select(Review).order_by(Review.synthetic_review_id)
        reviews = list((await session.execute(query)).scalars())
        if limit:
            reviews = reviews[:limit]
        result = await ReviewClusterer().cluster(session, reviews, checkpoint=session.commit)
        await session.commit()
    await engine.dispose()

    s = result.stats
    print(f"taxonomy v{result.taxonomy_version}: {s.reviews} reviews")
    print(
        f"  reused {s.reused}, pre-filtered {s.prefiltered}, sent to model {s.sent_to_model} "
        f"in {s.model_calls} calls ({s.tokens} tokens)"
    )
    print(
        f"  invalid labels {s.invalid_labels}, duplicates {s.duplicate_labels}, "
        f"skipped twice {s.missing_after_retry}, unlabelled {s.unlabelled}"
    )
    print(f"  non-Latin script {s.non_latin_script}, Hinglish-like {s.hinglish_likely}")
    if s.incomplete:
        print(f"  STOPPED EARLY: {s.stopped_reason}. Run again to resume.")

    print("\nTheme counts")
    for tid, n in sorted(result.counts.items(), key=lambda kv: -kv[1]):
        print(f"  {n:5d}  {100 * n / max(s.reviews, 1):5.1f}%  {tid}")
    print(
        f"\nsubstantive reviews {result.substantive}; other = {100 * result.other_share:.1f}% of them"
        f"  -> taxonomy_review {'RAISED' if result.taxonomy_review else 'not raised'}"
    )

    by_id = {r.synthetic_review_id: r for r in reviews}
    for c in result.clusters:
        print(
            f"\n{c.theme_id}: {c.count} reviews, subtopics {c.subtopic_counts}, 1-2 star {c.low_rated}"
        )
        for rid in c.review_ids[:examples]:
            print(textwrap.indent(textwrap.shorten(by_id[rid].text_redacted, 150), "    - "))
    others = [
        r
        for r in reviews
        if result.labels.get(r.synthetic_review_id)
        and result.labels[r.synthetic_review_id].theme_id == "other"
    ]
    if others:
        print(f"\nother: {len(others)} reviews (not reported). Examples:")
        for r in others[:examples]:
            print(textwrap.indent(textwrap.shorten(r.text_redacted, 150), "    - "))
    print(f"\n(taxonomy version {taxonomy.version}; labels saved in {db})")
    return 2 if s.incomplete else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", type=Path, default=Path("data/reviews_preview.db"))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--examples", type=int, default=4)
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.db, args.limit, args.examples)))
