"""Schedule gate (task 2.13): which hit of the weekly workflow runs, skips or records a missed week."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.core.clock import FrozenClock
from src.core.db import Alert, PipelineRun
from src.core.runs import record_missed, start_run
from src.weekly_loop.schedule_gate import SCHEDULED_CRON, decide, weekly_reference

# Monday 7 Dec 2026, 09:00 IST = 03:30 UTC.
REF = datetime(2026, 12, 7, 3, 30, tzinfo=UTC)
FIRST, SECOND, THIRD = SCHEDULED_CRON, "30 6 * * 1", "30 9 * * 1"


def at(**delta) -> datetime:
    return REF + timedelta(**delta)


async def add_run(session, status, started_at, pipeline="weekly_loop") -> None:
    session.add(
        PipelineRun(
            pipeline=pipeline,
            trigger="scheduled",
            status=status,
            started_at=started_at,
            finished_at=None if status == "running" else started_at + timedelta(minutes=5),
        )
    )
    await session.flush()


class TestWeeklyReference:
    def test_monday_0900_ist_exactly(self):
        assert weekly_reference(REF) == REF

    def test_one_minute_before_is_the_previous_week(self):
        assert weekly_reference(REF - timedelta(minutes=1)) == REF - timedelta(days=7)

    def test_later_in_the_week(self):
        assert weekly_reference(datetime(2026, 12, 9, 12, 0, tzinfo=UTC)) == REF

    def test_the_week_turns_over_in_ist_not_utc(self):
        # Sunday 20:00 UTC is already Monday 01:30 IST, but 09:00 IST has not come yet.
        assert weekly_reference(datetime(2026, 12, 13, 20, 0, tzinfo=UTC)) == REF
        assert weekly_reference(datetime(2026, 12, 14, 3, 30, tzinfo=UTC)) == REF + timedelta(
            days=7
        )

    def test_naive_times_are_refused(self):
        with pytest.raises(ValueError):
            weekly_reference(datetime(2026, 12, 7, 3, 30))


class TestRun:
    async def test_the_scheduled_hit_runs_as_scheduled(self, db_session):
        d = await decide(db_session, at(minutes=5), event="schedule", cron=FIRST)
        assert (d.action, d.trigger, d.reason) == ("run", "scheduled", "scheduled")
        assert d.reference == REF

    async def test_a_late_scheduled_hit_still_runs_within_six_hours(self, db_session):
        d = await decide(db_session, at(hours=4, minutes=30), event="schedule", cron=FIRST)
        assert (d.action, d.trigger) == (
            "run",
            "scheduled",
        )  # recognised by its cron, not the clock

    async def test_the_catch_up_hit_runs_when_nothing_happened(self, db_session):
        d = await decide(db_session, at(hours=3, minutes=1), event="schedule", cron=SECOND)
        assert (d.action, d.trigger, d.reason) == ("run", "catch_up", "catch_up_check")

    async def test_a_failed_run_is_retried_by_the_catch_up_hit(self, db_session):
        await add_run(db_session, "failed", at(minutes=2))
        d = await decide(db_session, at(hours=3, minutes=1), event="schedule", cron=SECOND)
        assert (d.action, d.trigger) == ("run", "catch_up")

    async def test_last_weeks_run_does_not_count(self, db_session):
        await add_run(db_session, "succeeded", REF - timedelta(days=7, minutes=-2))
        d = await decide(db_session, at(minutes=5), event="schedule", cron=FIRST)
        assert d.action == "run"

    async def test_an_ingestion_run_is_not_a_weekly_run(self, db_session):
        await add_run(db_session, "succeeded", at(minutes=2), pipeline="ingestion")
        assert (
            await decide(db_session, at(minutes=5), event="schedule", cron=FIRST)
        ).action == "run"


class TestSkip:
    @pytest.mark.parametrize("status", ["succeeded", "partially_published", "blocked"])
    async def test_a_finished_week_is_done_at_any_hit(self, db_session, status):
        await add_run(db_session, status, at(minutes=2))
        for cron, delta in (
            (FIRST, {"minutes": 5}),
            (SECOND, {"hours": 3}),
            (THIRD, {"hours": 6, "minutes": 5}),
        ):
            d = await decide(db_session, at(**delta), event="schedule", cron=cron)
            assert (d.action, d.reason) == ("skip", "already_done")

    async def test_a_running_run_holds_the_week(self, db_session):
        await add_run(db_session, "running", at(minutes=2))
        d = await decide(db_session, at(hours=3), event="schedule", cron=SECOND)
        assert (d.action, d.reason) == ("skip", "another_run_in_progress")

    async def test_a_recorded_miss_is_not_recorded_twice(self, db_session):
        await add_run(db_session, "missed", at(hours=6, minutes=2))
        d = await decide(db_session, at(hours=7), event="schedule", cron=THIRD)
        assert (d.action, d.reason) == ("skip", "missed_already_recorded")


class TestMissed:
    async def test_more_than_six_hours_late_is_missed(self, db_session):
        d = await decide(db_session, at(hours=6, minutes=3), event="schedule", cron=THIRD)
        assert (d.action, d.reason, d.trigger) == ("missed", "more_than_6h_late", None)

    async def test_the_boundary_is_missed(self, db_session):
        assert (
            await decide(db_session, at(hours=6), event="schedule", cron=THIRD)
        ).action == "missed"
        assert (
            await decide(db_session, at(hours=5, minutes=59), event="schedule", cron=SECOND)
        ).action == "run"

    async def test_a_failed_run_with_no_time_left_is_missed(self, db_session):
        await add_run(db_session, "failed", at(minutes=2))
        assert (
            await decide(db_session, at(hours=6, minutes=2), event="schedule", cron=THIRD)
        ).action == "missed"

    async def test_a_delayed_first_hit_beyond_six_hours_is_missed_too(self, db_session):
        assert (
            await decide(db_session, at(hours=7), event="schedule", cron=FIRST)
        ).action == "missed"

    async def test_record_missed_writes_a_run_and_an_error_alert(self, db_session):
        run = await record_missed(
            db_session, "weekly_loop", REF, FrozenClock(at(hours=6, minutes=3))
        )
        assert run.status == "missed" and run.finished_at is not None
        alert = (await db_session.execute(select(Alert))).scalar_one()
        assert (alert.code, alert.severity) == ("weekly_loop_missed", "error")
        assert alert.run_id == run.run_id

    async def test_a_missed_row_never_holds_the_lock(self, db_session):
        await record_missed(db_session, "weekly_loop", REF, FrozenClock(at(hours=7)))
        assert (await start_run(db_session, "weekly_loop", "catch_up")).status == "running"


class TestManualDispatch:
    async def test_an_operator_can_publish_a_late_week(self, db_session):
        d = await decide(db_session, at(days=2), event="workflow_dispatch")
        assert (d.action, d.trigger, d.reason) == ("run", "catch_up", "manual_catch_up")

    async def test_a_failed_week_can_be_retried_by_hand(self, db_session):
        await add_run(db_session, "failed", at(minutes=2))
        assert (await decide(db_session, at(days=1), event="workflow_dispatch")).action == "run"

    async def test_a_finished_week_is_not_published_twice(self, db_session):
        await add_run(db_session, "succeeded", at(minutes=2))
        d = await decide(db_session, at(days=1), event="workflow_dispatch")
        assert (d.action, d.reason) == ("skip", "already_done")


class TestManualPreviewDispatch:
    """workflow_dispatch with trigger=manual is a preview: it claims and publishes nothing (task 2.14)."""

    async def test_a_preview_runs_when_nothing_has_happened(self, db_session):
        d = await decide(
            db_session, at(days=2), event="workflow_dispatch", dispatch_trigger="manual"
        )
        assert (d.action, d.trigger, d.reason) == ("run", "manual", "manual_preview")

    @pytest.mark.parametrize(
        "status", ["succeeded", "partially_published", "blocked", "missed", "failed"]
    )
    async def test_a_preview_is_allowed_whatever_state_the_week_is_in(self, db_session, status):
        await add_run(db_session, status, at(minutes=2))
        d = await decide(
            db_session, at(days=1), event="workflow_dispatch", dispatch_trigger="manual"
        )
        assert (d.action, d.trigger) == ("run", "manual")

    async def test_a_preview_never_runs_beside_another_run(self, db_session):
        await add_run(db_session, "running", at(minutes=2))
        d = await decide(
            db_session, at(days=1), event="workflow_dispatch", dispatch_trigger="manual"
        )
        assert (d.action, d.reason) == ("skip", "another_run_in_progress")

    async def test_catch_up_dispatch_is_unchanged(self, db_session):
        await add_run(db_session, "succeeded", at(minutes=2))
        d = await decide(
            db_session, at(days=1), event="workflow_dispatch", dispatch_trigger="catch_up"
        )
        assert (d.action, d.reason) == ("skip", "already_done")

    async def test_a_scheduled_hit_never_becomes_a_preview(self, db_session):
        d = await decide(
            db_session, at(minutes=5), event="schedule", cron=FIRST, dispatch_trigger="manual"
        )
        assert d.trigger == "scheduled"
