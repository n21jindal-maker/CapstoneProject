"""Week-on-week trends (task 2.15, edge-case 2.18): baseline, compared by share, not comparable."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from src.core.db import Pulse, PulseWindow, Review, Theme
from src.weekly_loop.clusterer import ThemeCluster
from src.weekly_loop.trends import (
    BASELINE_NOTE,
    FLAT_POINTS,
    ThemeTrend,
    TrendReport,
    compute_trends,
    trend_phrase,
)

END = datetime(2026, 11, 30, 3, 30, tzinfo=UTC)


def cluster(theme_id: str, count: int, label: str | None = None) -> ThemeCluster:
    return ThemeCluster(
        theme_id,
        label or theme_id.title(),
        count,
        tuple(f"{theme_id}-{i}" for i in range(count)),
        {},
        0,
    )


async def add_week(
    session,
    themes: dict[str, int],
    *,
    total: int,
    ends: datetime = END,
    version: int | None = 2,
    status: str = "published",
    tag: str = "w1",
):
    """A published window with `total` claimed reviews and one THEME row per theme."""
    window = PulseWindow(
        pulse_window_id=f"win-{tag}",
        window_start=ends - timedelta(days=7),
        window_end=ends,
        is_manual=False,
    )
    session.add(window)
    await session.flush()
    session.add(
        Pulse(
            pulse_id=f"pulse-{tag}",
            pulse_window_id=window.pulse_window_id,
            status=status,
            taxonomy_version=version,
            content="x",
            word_count=1,
        )
    )
    for i in range(total):
        session.add(
            Review(
                synthetic_review_id=f"{tag}-r{i}",
                hashed_store_id=f"{tag}-h{i}",
                rating=3,
                text_redacted="text",
                review_date=date(2026, 11, 28),
                ingested_on=ends,
                pulse_window_id=window.pulse_window_id,
            )
        )
    for theme_id, n in themes.items():
        session.add(
            Theme(
                theme_id=f"{window.pulse_window_id}:{theme_id}",
                label=theme_id,
                pulse_window_id=window.pulse_window_id,
                review_count=n,
                window_start=window.window_start,
                window_end=window.window_end,
            )
        )
    await session.flush()


class TestBaseline:
    async def test_no_earlier_pulse_is_a_baseline_not_a_crash(self, db_session):
        report = await compute_trends(db_session, [cluster("fees_charges", 5)], 20, 2)
        assert report.status == "baseline" and report.baseline
        assert report.themes == () and report.previous_pulse_id is None
        assert BASELINE_NOTE == "Baseline week: no earlier pulse to compare with."

    async def test_a_preview_is_never_a_reference(self, db_session):
        db_session.add(
            Pulse(
                pulse_id="prev", pulse_window_id=None, status="preview", content="x", word_count=1
            )
        )
        await db_session.flush()
        assert (
            await compute_trends(db_session, [cluster("fees_charges", 5)], 20, 2)
        ).status == "baseline"


class TestCompared:
    async def test_shares_not_counts(self, db_session):
        # Last time: a 10-week backfill of 1000 reviews. Now: a week of 100. Same share, no change.
        await add_week(db_session, {"fees_charges": 100}, total=1000)
        report = await compute_trends(db_session, [cluster("fees_charges", 10)], 100, 2)
        (t,) = report.themes
        assert report.status == "compared"
        assert (t.share, t.previous_share, t.delta_points, t.direction) == (0.1, 0.1, 0.0, "flat")
        assert (t.count, t.previous_count) == (10, 100)
        assert report.previous_pulse_id == "pulse-w1" and report.previous_review_count == 1000

    @pytest.mark.parametrize(
        ("count", "direction", "delta"),
        [
            (400, "up", 20.0),
            (100, "down", -10.0),
            (200, "flat", 0.0),
            (205, "flat", 0.5),  # under one point either way is flat
            (195, "flat", -0.5),
            (210, "up", 1.0),  # exactly FLAT_POINTS is a change
            (190, "down", -1.0),
        ],
    )
    async def test_direction_and_the_flat_band(self, db_session, count, direction, delta):
        assert FLAT_POINTS == 1.0
        await add_week(db_session, {"fees_charges": 200}, total=1000)  # 20% before
        report = await compute_trends(db_session, [cluster("fees_charges", count)], 1000, 2)
        assert (report.themes[0].direction, report.themes[0].delta_points) == (direction, delta)

    async def test_a_theme_that_had_no_reviews_is_new(self, db_session):
        await add_week(db_session, {"fees_charges": 20}, total=100)
        report = await compute_trends(db_session, [cluster("support_trust", 15)], 100, 2)
        (t,) = report.themes
        assert (t.direction, t.previous_count, t.delta_points) == ("new", 0, 15.0)

    async def test_the_latest_real_pulse_is_the_reference(self, db_session):
        await add_week(
            db_session, {"fees_charges": 50}, total=100, ends=END - timedelta(days=7), tag="old"
        )
        await add_week(db_session, {"fees_charges": 10}, total=100, ends=END, tag="new")
        report = await compute_trends(db_session, [cluster("fees_charges", 10)], 100, 2)
        assert report.previous_pulse_id == "pulse-new" and report.themes[0].direction == "flat"

    async def test_a_partially_published_pulse_is_still_a_reference(self, db_session):
        await add_week(db_session, {"fees_charges": 20}, total=100, status="partially_published")
        assert (
            await compute_trends(db_session, [cluster("fees_charges", 20)], 100, 2)
        ).status == "compared"


class TestNotComparable:
    @pytest.mark.parametrize("previous", [1, 3, None])
    async def test_a_different_or_unknown_taxonomy_version(self, db_session, previous):
        await add_week(db_session, {"fees_charges": 20}, total=100, version=previous)
        report = await compute_trends(db_session, [cluster("fees_charges", 20)], 100, 2)
        assert report.status == "not_comparable" and report.themes == ()
        assert report.previous_taxonomy_version == previous and report.notes == (
            "taxonomy_version_changed",
        )

    async def test_an_empty_window_cannot_be_compared(self, db_session):
        await add_week(db_session, {"fees_charges": 20}, total=0)
        report = await compute_trends(db_session, [cluster("fees_charges", 20)], 100, 2)
        assert report.status == "not_comparable" and report.notes == ("empty_window",)


class TestWording:
    def trend(self, direction, delta=None) -> ThemeTrend:
        return ThemeTrend("t", "T", 5, 0.05, 3, 0.03, delta, direction)

    def test_phrases(self):
        assert trend_phrase(self.trend("up", 2.14)) == "up 2.1 pts vs last pulse"
        assert trend_phrase(self.trend("down", -3.0)) == "down 3.0 pts vs last pulse"
        assert trend_phrase(self.trend("flat", 0.2)) == "flat vs last pulse"
        assert trend_phrase(self.trend("new", 4.0)) == "new since last pulse"

    def test_no_comparison_no_phrase(self):
        assert trend_phrase(None) is None
        assert trend_phrase(ThemeTrend("t", "T", 5, 0.05)) is None

    def test_json_round_trip(self):
        report = TrendReport(
            "compared",
            (self.trend("up", 2.14),),
            previous_pulse_id="p",
            previous_window_end=END,
            previous_taxonomy_version=2,
            previous_review_count=100,
        )
        assert TrendReport.from_json(report.to_json()) == report
        base = TrendReport("baseline", notes=("first_pulse",))
        assert TrendReport.from_json(base.to_json()) == base

    def test_summary_is_counts_and_codes_only(self):
        report = TrendReport("compared", (self.trend("up", 2.14),), previous_pulse_id="p")
        assert report.summary() == {
            "status": "compared",
            "themes": {"t": "up"},
            "previous_pulse_id": "p",
        }
