"""
schedule_gate.py — should this workflow hit run the weekly loop? (plan task 2.13, arch §11.3)

GitHub Actions fires the weekly workflow three times on Monday (03:30, 06:30 and 09:30 UTC, that is
09:00, 12:00 and 15:00 IST) because scheduled runs can be delayed or dropped. Every hit asks this gate
first, and the gate reads the database, so the answer survives a lost or repeated trigger:

    decision = await decide(session, now, event="schedule", cron="30 6 * * 1")
    decision.action     # run | skip | missed
    decision.trigger    # scheduled | catch_up   (when action is run)

Rules, for "this week" = since the latest Monday 09:00 IST at or before *now*:

* A weekly run since then with status ``succeeded``, ``partially_published`` or ``blocked`` means the
  week is **done** (``skip``): partial and blocked runs are not retried by a cron hit, because the pulse
  is stored or a person must look (task 2.18 re-publishes). A ``missed`` row means it was already
  recorded (``skip``). A ``running`` row means another run holds the lock (``skip``).
* Otherwise, within **6 hours** of 09:00 IST it **runs**: trigger ``scheduled`` for the first cron,
  ``catch_up`` for the others. A ``failed`` run (for example an unfinished labelling run after a rate
  limit, whose labels are saved) is retried this way.
* After 6 hours it is **missed**: the caller records a ``missed`` run and an alert (``record_missed``).
* A manual dispatch (``workflow_dispatch``) has two forms. ``manual`` is a **preview** (task 2.14): it
  claims and publishes nothing, so it runs at any time unless another run is in progress. ``catch_up`` is
  an operator publishing a week that did not complete: it runs at any time unless the week is already done.

The first cron is recognised by its string, not by the clock, because GitHub's start time drifts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import IST
from src.core.db import PipelineRun

Action = Literal["run", "skip", "missed"]

#: The cron expression that is the real scheduled run (09:00 IST); the others are catch-up checks.
SCHEDULED_CRON = "30 3 * * 1"
CATCH_UP_WINDOW = timedelta(hours=6)
DONE_STATUSES = frozenset({"succeeded", "partially_published", "blocked"})


@dataclass(frozen=True)
class GateDecision:
    action: Action
    reason: str
    reference: datetime  # this week's Monday 09:00 IST, in UTC
    trigger: Literal["scheduled", "catch_up", "manual"] | None = None


def weekly_reference(now: datetime) -> datetime:
    """The latest Monday 09:00 IST at or before *now* (UTC, aware)."""
    if now.tzinfo is None:
        raise ValueError("naive time; pass an aware datetime")
    local = now.astimezone(IST)
    monday = local.date() - timedelta(days=local.weekday())
    reference = datetime.combine(monday, time(9, 0), tzinfo=IST)
    if reference > local:
        reference -= timedelta(days=7)
    return reference.astimezone(UTC)


async def decide(
    session: AsyncSession,
    now: datetime,
    *,
    event: str,
    cron: str | None = None,
    dispatch_trigger: str | None = None,
) -> GateDecision:
    reference = weekly_reference(now)
    rows = await session.execute(
        select(PipelineRun.status).where(
            PipelineRun.pipeline == "weekly_loop", PipelineRun.started_at >= reference
        )
    )
    statuses = {s for (s,) in rows}

    if "running" in statuses:
        return GateDecision("skip", "another_run_in_progress", reference)
    if event == "workflow_dispatch" and dispatch_trigger == "manual":
        # A preview claims and publishes nothing, so it is allowed at any time, finished week or not.
        return GateDecision("run", "manual_preview", reference, "manual")
    if statuses & DONE_STATUSES:
        return GateDecision("skip", "already_done", reference)
    if "missed" in statuses:
        return GateDecision("skip", "missed_already_recorded", reference)

    if event == "workflow_dispatch":
        return GateDecision("run", "manual_catch_up", reference, "catch_up")
    if now - reference >= CATCH_UP_WINDOW:
        return GateDecision("missed", "more_than_6h_late", reference)
    first = (cron or "").strip() == SCHEDULED_CRON
    return GateDecision(
        "run",
        "scheduled" if first else "catch_up_check",
        reference,
        "scheduled" if first else "catch_up",
    )
