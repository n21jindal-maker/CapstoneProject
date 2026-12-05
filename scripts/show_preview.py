#!/usr/bin/env python
"""
show_preview.py — print the stored pulse: the current preview, or the latest real pulse (task 2.14).

A manual run keeps its result as a ``preview`` pulse (no window, nothing published). Download the
``app-state`` artifact of the GitHub run (or use your local database) and read it here:

    python scripts/show_preview.py                         # the preview in the app database
    python scripts/show_preview.py --db data/groww_loop.db
    python scripts/show_preview.py --published             # the latest real pulse instead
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

from src.core.config import settings  # noqa: E402
from src.core.db import FeeExplainer, Pulse  # noqa: E402
from src.weekly_loop.trends import TrendReport  # noqa: E402


async def main(db: Path | None, published: bool) -> int:
    url = f"sqlite+aiosqlite:///{db.as_posix()}" if db else settings.database_url
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            query = select(Pulse).order_by(Pulse.generated_at.desc()).limit(1)
            query = (
                query.where(Pulse.status != "preview")
                if published
                else query.where(Pulse.status == "preview")
            )
            pulse = (await session.execute(query)).scalar_one_or_none()
            if pulse is None:
                print(
                    "No real pulse stored."
                    if published
                    else "No preview stored. Run a manual weekly run first."
                )
                return 1
            explainer = (
                await session.execute(
                    select(FeeExplainer).where(FeeExplainer.pulse_id == pulse.pulse_id)
                )
            ).scalar_one_or_none()
    finally:
        await engine.dispose()

    print(
        f"[{pulse.status.upper()}] pulse {pulse.pulse_id}, generated {pulse.generated_at}, "
        f"{pulse.word_count} words, taxonomy v{pulse.taxonomy_version}\n"
    )
    print(pulse.content)
    if explainer:
        print(
            f"\nFee explainer ({explainer.fee_topic}, {'canonical' if explainer.is_canonical else 'not canonical'}):"
        )
        print(explainer.content)
        print(
            f"Sources: {explainer.source_link_1}"
            + (f" | {explainer.source_link_2}" if explainer.source_link_2 else "")
        )
        print(f"Last checked: {explainer.last_checked}")
    if pulse.trend_json:
        print(f"\nTrend: {TrendReport.from_json(pulse.trend_json).summary()}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", type=Path, help="SQLite file (default: the app database)")
    ap.add_argument(
        "--published", action="store_true", help="show the latest real pulse, not the preview"
    )
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.db, args.published)))
