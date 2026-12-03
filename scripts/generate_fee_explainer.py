#!/usr/bin/env python
"""
generate_fee_explainer.py — build a PREVIEW fee explainer for the top fee confusion (tasks 2.6 and 2.8).

Reads the labelled reviews of a preview database (scripts/cluster_reviews.py or generate_pulse.py
labels them), finds the most frequent fee subtopic and builds its explainer from the corpus in
chroma_db. Nothing is published or stored. Use --topic to try a subtopic directly, for example
``--topic exit_load``, since the real top fee confusion (brokerage) has no corpus page and is skipped.

    python scripts/generate_fee_explainer.py
    python scripts/generate_fee_explainer.py --topic exit_load
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from src.core.clock import system_clock  # noqa: E402
from src.core.db import Base, Review  # noqa: E402
from src.core.taxonomy import FEE_THEME, taxonomy  # noqa: E402
from src.weekly_loop.clusterer import FeeConfusion, ReviewClusterer  # noqa: E402
from src.weekly_loop.fee_explainer import FeeExplainerGenerator  # noqa: E402
from src.weekly_loop.pulse_window import preview_window  # noqa: E402
from src.weekly_loop.validators import Validators  # noqa: E402


async def top_fee(db: Path) -> FeeConfusion | None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        window = await preview_window(session, system_clock.now())
        reviews = list(
            (await session.execute(select(Review).order_by(Review.synthetic_review_id))).scalars()
        )
        result = await ReviewClusterer().cluster(
            session, reviews, window.window_start, window.window_end, checkpoint=session.commit
        )
        await session.commit()
    await engine.dispose()
    if result.incomplete:
        print(f"Labelling stopped early ({result.stats.stopped_reason}); run again to resume.")
        return None
    return result.top_fee_confusion


async def main(db: Path, topic: str | None) -> int:
    if topic:
        sub = taxonomy.themes[FEE_THEME].subtopics.get(topic)
        if sub is None:
            print(f"Unknown fee topic {topic!r}; choose from {taxonomy.fee_topics}")
            return 1
        fee: FeeConfusion | None = FeeConfusion(topic, 0, (), bool(sub.keywords), {})
    else:
        if not db.exists():
            print(f"{db} does not exist. Run scripts/ingest_reviews.py first.")
            return 1
        fee = await top_fee(db)
        print(
            f"Top fee confusion: {fee.subtopic} ({fee.count} reviews)" if fee else "No fee reviews."
        )
    outcome = await FeeExplainerGenerator().generate(fee)
    if outcome.explainer is None:
        print(f"No explainer: {outcome.skipped_reason} (topic {outcome.fee_topic})")
        return 0
    e = outcome.explainer
    print()
    print(e.text)
    print(
        f"\n--- {len(e.bullets)} bullets (cap 6), model {e.model}, {e.tokens} tokens, prompt {e.prompt_version}"
    )
    print(f"--- fallback: {e.fallback_reason or 'none (model wording)'}")
    found = Validators().validate_explainer(e)
    print(
        "--- validators: "
        + ("all passed" if not found else "BLOCKED " + "; ".join(map(str, found)))
    )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", type=Path, default=Path("data/reviews_preview.db"))
    ap.add_argument("--topic", help="skip the reviews and explain this fee subtopic")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.db, args.topic)))
