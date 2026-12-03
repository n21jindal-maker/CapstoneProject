#!/usr/bin/env python
"""
generate_pulse.py — build a PREVIEW weekly pulse from the stored reviews (tasks 2.4 to 2.7).

Reads the reviews of a preview database (default data/reviews_preview.db), labels any that are not yet
labelled (scripts/cluster_reviews.py does the same; labels are reused), picks the top themes and asks
the pulse model for quote picks and action ideas. Nothing is published, claimed or stored except the
review labels. The model is ``PULSE_LLM_PROVIDER`` if set (for example ``gemini``), else the app's.

    python scripts/generate_pulse.py
    python scripts/generate_pulse.py --db data/reviews_preview.db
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
from src.weekly_loop.clusterer import ReviewClusterer  # noqa: E402
from src.weekly_loop.pulse_generator import PulseGenerationFailed, PulseGenerator  # noqa: E402
from src.weekly_loop.pulse_window import preview_window  # noqa: E402
from src.weekly_loop.validators import Validators  # noqa: E402


async def main(db: Path) -> int:
    if not db.exists():
        print(f"{db} does not exist. Run scripts/ingest_reviews.py first.")
        return 1
    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        cutoff = system_clock.now()
        window = await preview_window(session, cutoff)
        reviews = list(
            (await session.execute(select(Review).order_by(Review.synthetic_review_id))).scalars()
        )
        result = await ReviewClusterer().cluster(
            session, reviews, window.window_start, window.window_end, checkpoint=session.commit
        )
        await session.commit()
        if result.incomplete:
            print(f"Labelling stopped early ({result.stats.stopped_reason}); run again to resume.")
            return 2
        generator = PulseGenerator()
        try:
            draft = await generator.generate(result, reviews, window)
        except PulseGenerationFailed as exc:
            print(f"Pulse failed: {exc}")
            return 1
    await engine.dispose()

    print(draft.text)
    print(
        f"\n--- {draft.word_count} words (cap 250), model {draft.model}, {draft.tokens} tokens, prompt {draft.prompt_version}"
    )
    print(
        f"--- quote fallbacks {draft.quote_fallbacks}, themes without a quote {list(draft.themes_without_quote)}"
    )
    report = Validators().validate_pulse(draft, reviews)
    print(
        "--- validators: "
        + ("all passed" if not report else "BLOCKED " + "; ".join(map(str, report)))
    )
    fee = result.top_fee_confusion
    if fee:
        print(f"--- top fee confusion: {fee.subtopic} ({fee.count}), explainable={fee.explainable}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", type=Path, default=Path("data/reviews_preview.db"))
    sys.exit(asyncio.run(main(ap.parse_args().db)))
