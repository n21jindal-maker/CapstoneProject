#!/usr/bin/env python
"""
should_run_weekly.py — the gate in front of the weekly loop in GitHub Actions (plan task 2.13).

Every hit of the weekly workflow asks it first (see src/weekly_loop/schedule_gate.py). It reads the app
database, decides ``run`` / ``skip`` / ``missed`` and, for ``missed``, records a ``missed`` run plus an
error alert. It prints the decision and, with --output (the $GITHUB_OUTPUT file), writes

    action=run|skip|missed
    trigger=scheduled|catch_up|manual   (only for run)
    reason=<code>

It always exits 0: the workflow reads the outputs, saves the state and only then fails a missed week.

    python scripts/should_run_weekly.py --event schedule --cron "30 6 * * 1"
    python scripts/should_run_weekly.py --event workflow_dispatch
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from src.core.clock import system_clock  # noqa: E402
from src.core.config import settings  # noqa: E402
from src.core.runs import record_missed  # noqa: E402
from src.weekly_loop.schedule_gate import decide  # noqa: E402


async def main(
    event: str, cron: str | None, output: Path | None, dispatch_trigger: str | None
) -> int:
    engine = create_async_engine(settings.database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            decision = await decide(
                session,
                system_clock.now(),
                event=event,
                cron=cron,
                dispatch_trigger=dispatch_trigger or None,
            )
            if decision.action == "missed":
                await record_missed(session, "weekly_loop", decision.reference)
    finally:
        await engine.dispose()
    lines = [f"action={decision.action}", f"reason={decision.reason}"]
    if decision.trigger:
        lines.append(f"trigger={decision.trigger}")
    print(f"Gate: {', '.join(lines)} (week of {decision.reference.isoformat()})")
    if output:
        with output.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--event", required=True, help="schedule or workflow_dispatch")
    ap.add_argument("--cron", help="the cron expression that fired (github.event.schedule)")
    ap.add_argument("--output", type=Path, help="the $GITHUB_OUTPUT file")
    ap.add_argument(
        "--dispatch-trigger", help="for workflow_dispatch: manual (preview) or catch_up"
    )
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.event, args.cron, args.output, args.dispatch_trigger)))
