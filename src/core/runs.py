"""
runs.py — Pipeline run records, run locks and alerts (architecture §11.3).

A PIPELINE_RUN row with status 'running' is the lock for its pipeline. A unique
partial index makes a second concurrent run impossible at the database level, so
scheduled and manual triggers can never overlap.

    run = await start_run(session, "weekly_loop", trigger="manual", actor="u-1")
    ...
    await finish_run(session, run, status="succeeded", summary={"reviews": 42})
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import Clock, system_clock
from src.core.db import Alert, PipelineRun

Pipeline = Literal["ingestion", "weekly_loop", "republish"]
Trigger = Literal["scheduled", "manual", "catch_up"]
FinalStatus = Literal[
    "succeeded",
    "succeeded_with_failures",
    "partially_published",
    "blocked",
    "failed",
    "missed",
]

STALE_AFTER = timedelta(hours=2)


class PipelineBusy(Exception):
    """Another run of this pipeline holds the lock (API maps this to HTTP 409)."""


async def start_run(
    session: AsyncSession,
    pipeline: Pipeline,
    trigger: Trigger,
    actor: str | None = None,
    clock: Clock = system_clock,
) -> PipelineRun:
    now = clock.now()
    # A crashed run must not hold the lock forever.
    await session.execute(
        update(PipelineRun)
        .where(
            PipelineRun.pipeline == pipeline,
            PipelineRun.status == "running",
            PipelineRun.started_at < now - STALE_AFTER,
        )
        .values(status="abandoned", finished_at=now)
    )
    run = PipelineRun(
        pipeline=pipeline, trigger=trigger, status="running", started_at=now, actor=actor
    )
    session.add(run)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise PipelineBusy(f"{pipeline} is already running") from exc
    return run


async def finish_run(
    session: AsyncSession,
    run: PipelineRun,
    status: FinalStatus,
    summary: dict[str, Any] | None = None,
    clock: Clock = system_clock,
) -> None:
    run.status = status
    run.finished_at = clock.now()
    if summary is not None:
        run.summary = json.dumps(summary, sort_keys=True, default=str)
    await session.commit()


async def raise_alert(
    session: AsyncSession,
    code: str,
    message: str,
    severity: Literal["info", "warning", "error"] = "error",
    run: PipelineRun | None = None,
    clock: Clock = system_clock,
) -> Alert:
    alert = Alert(
        run_id=run.run_id if run else None,
        severity=severity,
        code=code,
        message=message,
        raised_at=clock.now(),
    )
    session.add(alert)
    await session.commit()
    return alert


async def record_missed(
    session: AsyncSession,
    pipeline: Pipeline,
    expected_at: datetime,
    clock: Clock = system_clock,
) -> PipelineRun:
    """
    Record that a scheduled run never happened (arch §11.3): a finished run row with status ``missed``
    and an error alert. It never holds the lock (the unique index covers ``running`` rows only).
    """
    now = clock.now()
    run = PipelineRun(
        pipeline=pipeline,
        trigger="scheduled",
        status="missed",
        started_at=now,
        finished_at=now,
        summary=json.dumps({"expected_at": expected_at.isoformat()}, sort_keys=True),
    )
    session.add(run)
    await session.commit()
    await raise_alert(
        session,
        f"{pipeline}_missed",
        f"The scheduled {pipeline} run due at {expected_at.isoformat()} did not happen.",
        "error",
        run,
        clock,
    )
    return run


async def is_running(session: AsyncSession, pipeline: Pipeline) -> bool:
    result = await session.execute(
        select(PipelineRun.run_id).where(
            PipelineRun.pipeline == pipeline, PipelineRun.status == "running"
        )
    )
    return result.first() is not None
