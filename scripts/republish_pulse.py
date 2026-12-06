#!/usr/bin/env python
"""
republish_pulse.py — re-run only the Google steps for a stored pulse (plan task 2.18).

For a pulse whose weekly run ended ``partially_published`` (the Docs append or the Gmail draft failed, or
could not be confirmed), or was left ``validated`` by a crash. The pulse id is in the failed run's alert
and summary. The Docs append is skipped if the pulse already has a ``doc_url``, the draft if it already has
a ``gmail_draft_id``; mail is never sent.

If the last Docs attempt ended ``uncertain`` the append may already be in the Doc, and the Docs server
cannot read a Doc, so look for the line ``Pulse <id> · <window>`` in the Doc yourself and, only if it is
absent, pass --docs-confirmed-absent.

    python scripts/republish_pulse.py --pulse-id <id> --db data/trial.db     # a scratch database
    python scripts/republish_pulse.py --pulse-id <id> --confirm              # the app database, for real

Exit codes: 0 published, 3 still partial, 2 another republish is running, 4 refused (no such pulse, not
republishable, or an uncertain Docs append that is not confirmed absent).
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
from src.weekly_loop.republish import Republisher, RepublishError  # noqa: E402


async def main(
    pulse_id: str,
    db: Path | None,
    confirm: bool,
    docs_confirmed_absent: bool,
    summary_file: Path | None,
) -> int:
    if db is None and not confirm:
        print("This runs against the app database and publishes for real.")
        print("Pass --confirm to do that, or --db <file> to use a scratch database.")
        return 4
    url = f"sqlite+aiosqlite:///{db.as_posix()}" if db else settings.database_url
    engine = create_async_engine(url)
    if db:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            result = await Republisher().republish(
                session,
                pulse_id,
                docs_confirmed_absent=docs_confirmed_absent,
                actor="republish_pulse.py",
            )
    except PipelineBusy:
        print("Another republish is in progress (the lock is held).")
        return 2
    except RepublishError as exc:
        print(f"Refused ({exc.code}): {exc}")
        return 4
    finally:
        await engine.dispose()
    text = json.dumps(result.summary(), indent=2)
    print(text)
    if summary_file:  # GitHub's $GITHUB_STEP_SUMMARY: identifiers and statuses only
        with summary_file.open("a", encoding="utf-8") as fh:
            fh.write(f"### Republish: {result.status}\n\n```json\n{text}\n```\n")
    return 0 if result.complete else 3


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--pulse-id", required=True)
    ap.add_argument("--db", type=Path, help="scratch SQLite file instead of the app database")
    ap.add_argument("--confirm", action="store_true", help="allow running against the app database")
    ap.add_argument(
        "--docs-confirmed-absent",
        action="store_true",
        help="the Doc was checked and the pulse marker is not in it",
    )
    ap.add_argument(
        "--summary-file", type=Path, help="append the result here (GitHub step summary)"
    )
    args = ap.parse_args()
    sys.exit(
        asyncio.run(
            main(
                args.pulse_id, args.db, args.confirm, args.docs_confirmed_absent, args.summary_file
            )
        )
    )
