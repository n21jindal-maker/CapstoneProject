"""Run lock, clock and keyed hashing (Phase 0 carry-over 0.16)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.core.clock import FrozenClock, to_ist
from src.core.hashing import hashed_store_id, input_hash, keyed_hash
from src.core.runs import PipelineBusy, finish_run, is_running, raise_alert, start_run

T0 = datetime(2026, 11, 23, 3, 30, tzinfo=UTC)  # Monday 09:00 IST


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


class TestRunLock:
    async def test_second_concurrent_run_is_rejected(self, db_session, clock):
        await start_run(db_session, "weekly_loop", "scheduled", clock=clock)
        with pytest.raises(PipelineBusy):
            await start_run(db_session, "weekly_loop", "manual", clock=clock)

    async def test_pipelines_lock_independently(self, db_session, clock):
        await start_run(db_session, "weekly_loop", "scheduled", clock=clock)
        await start_run(db_session, "ingestion", "manual", clock=clock)
        assert await is_running(db_session, "ingestion")

    async def test_finished_run_releases_lock(self, db_session, clock):
        run = await start_run(db_session, "weekly_loop", "scheduled", clock=clock)
        await finish_run(db_session, run, "succeeded", {"reviews": 3}, clock=clock)
        assert not await is_running(db_session, "weekly_loop")
        await start_run(db_session, "weekly_loop", "manual", clock=clock)

    async def test_stale_run_is_abandoned_and_lock_released(self, db_session, clock):
        old = await start_run(db_session, "weekly_loop", "scheduled", clock=clock)
        clock.advance(timedelta(hours=2, minutes=1))
        await start_run(db_session, "weekly_loop", "manual", clock=clock)
        await db_session.refresh(old)
        assert old.status == "abandoned"

    async def test_timestamps_round_trip_as_aware_utc(self, db_session, clock):
        run = await start_run(db_session, "ingestion", "manual", clock=clock)
        await db_session.refresh(run)
        assert run.started_at == T0
        assert run.started_at.tzinfo is not None

    async def test_naive_datetime_is_rejected(self, db_session):
        from src.core.db import PipelineRun

        db_session.add(
            PipelineRun(pipeline="ingestion", trigger="manual", started_at=datetime(2026, 1, 1))
        )
        with pytest.raises(Exception, match="naive datetime"):
            await db_session.commit()

    async def test_alert_links_to_run(self, db_session, clock):
        run = await start_run(db_session, "ingestion", "manual", clock=clock)
        alert = await raise_alert(
            db_session, "ingestion_parse_empty", "0 chunks for hdfc-mid-cap", run=run, clock=clock
        )
        assert alert.run_id == run.run_id
        assert alert.raised_at == T0


class TestClock:
    def test_frozen_clock_advances(self, clock):
        clock.advance(timedelta(days=7))
        assert clock.now() == T0 + timedelta(days=7)

    def test_frozen_clock_requires_aware_time(self):
        with pytest.raises(ValueError):
            FrozenClock(datetime(2026, 1, 1))

    def test_ist_display(self):
        assert to_ist(T0).hour == 9


class TestHashing:
    def test_store_id_hash_is_keyed(self):
        assert keyed_hash("gp:abc", secret="s1") != keyed_hash("gp:abc", secret="s2")

    def test_store_id_hash_is_stable_and_not_raw(self):
        assert hashed_store_id("gp:abc") == hashed_store_id("gp:abc")
        assert "gp:abc" not in hashed_store_id("gp:abc")

    def test_input_hash_is_short(self):
        assert len(input_hash("what is the exit load?")) == 16
