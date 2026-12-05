#!/usr/bin/env python
"""
run_weekly.py — run the weekly loop once (plan task 2.12).

Fetches new Play Store reviews, builds the pulse and the fee explainer, validates them and, if they pass,
CLAIMS the window, stores the pulse and publishes to Google Docs and a Gmail draft through the Workspace
MCP server (never sends mail). With MCP_SERVER_URL empty nothing reaches Google and the run ends as
``partially_published`` (stored, Google steps ``not_configured``).

    python scripts/run_weekly.py --db data/trial.db           # a scratch database: safe to try
    python scripts/run_weekly.py --confirm                    # the app database (real, claims reviews)

A ``--trigger manual`` run is a PREVIEW (task 2.14): the whole pipeline, but it claims no review and
publishes nothing; read it with scripts/show_preview.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from src.core.config import settings  # noqa: E402
from src.core.db import Base  # noqa: E402
from src.core.runs import PipelineBusy  # noqa: E402
from src.weekly_loop.weekly_pipeline import WeeklyPipeline  # noqa: E402


async def main(db: Path | None, trigger: str, confirm: bool, summary_file: Path | None) -> int:
    if db is None and not confirm:
        print("This runs against the app database and publishes for real.")
        print("Pass --confirm to do that, or --db <file> to use a scratch database.")
        return 1
    url = f"sqlite+aiosqlite:///{db.as_posix()}" if db else settings.database_url
    engine = create_async_engine(url)
    if db:
        db.parent.mkdir(parents=True, exist_ok=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            result = await WeeklyPipeline().run(session, trigger=trigger, actor="run_weekly.py")  # type: ignore[arg-type]
    except PipelineBusy:
        print("Another weekly run is in progress (the lock is held).")
        return 2
    finally:
        await engine.dispose()
    text = json.dumps(result.summary(), indent=2, default=str)
    print(text)
    if summary_file:  # GitHub's $GITHUB_STEP_SUMMARY: counts and codes only, never review text
        with summary_file.open("a", encoding="utf-8") as fh:
            fh.write(f"### Weekly pulse: {result.outcome}\n\n```json\n{text}\n```\n")
    return 0 if result.outcome in ("published", "preview") else 3


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--db", type=Path, help="scratch SQLite file instead of the app database")
    ap.add_argument("--trigger", choices=["scheduled", "catch_up", "manual"], default="scheduled")
    ap.add_argument("--confirm", action="store_true", help="allow running against the app database")
    ap.add_argument(
        "--summary-file", type=Path, help="append the run summary here (GitHub step summary)"
    )
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.db, args.trigger, args.confirm, args.summary_file)))
