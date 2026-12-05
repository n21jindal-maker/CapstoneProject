"""
trends.py — week-on-week comparison of the top themes (plan task 2.15, edge-case 2.18).

    report = await compute_trends(session, result.top_themes, window.review_count, result.taxonomy_version)
    report.status            # baseline | compared | not_comparable

* **Baseline.** The very first pulse has no earlier pulse to compare with. It is marked ``baseline`` and
  carries no comparison: never a crash, never a comparison against null (edge-case 2.18).
* **Compared.** Each top theme is compared with the latest *real* pulse (a preview is never a reference):
  its **share of all reviews in the window**, in percentage points. Shares, not counts, because windows
  differ in size: the first window is the whole backfill, later ones are a week. A theme that had no review
  in the previous window is ``new``; a change under 1 point is ``flat``.
* **Not comparable.** The taxonomy version changed (or the previous pulse did not record one), so the
  counts mean different things (arch §4.4). The pulse already says the version changed; no numbers are
  compared.

The comparison reads what 2.12 stores for every published window: the ``THEME`` rows (review count per
theme) and the window's claimed reviews (the total). The report itself is stored on the pulse
(``PULSE.trend_json``) so a later view needs no recomputation. Counts, shares and identifiers only.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import Pulse, PulseWindow, Review, Theme
from src.weekly_loop.clusterer import ThemeCluster

Status = Literal["baseline", "compared", "not_comparable"]
Direction = Literal["new", "up", "down", "flat"]

#: A change smaller than this many percentage points counts as flat.
FLAT_POINTS = 1.0
BASELINE_NOTE = "Baseline week: no earlier pulse to compare with."


@dataclass(frozen=True)
class ThemeTrend:
    theme_id: str
    label: str
    count: int
    share: float  # of all reviews in the window, 0..1
    previous_count: int | None = None
    previous_share: float | None = None
    delta_points: float | None = None  # percentage points of all reviews, signed
    direction: Direction | None = None


@dataclass(frozen=True)
class TrendReport:
    status: Status
    themes: tuple[ThemeTrend, ...] = ()
    previous_pulse_id: str | None = None
    previous_window_end: datetime | None = None
    previous_taxonomy_version: int | None = None
    previous_review_count: int | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def baseline(self) -> bool:
        return self.status == "baseline"

    def by_theme(self) -> dict[str, ThemeTrend]:
        return {t.theme_id: t for t in self.themes}

    def to_json(self) -> str:
        data = asdict(self)
        if self.previous_window_end:
            data["previous_window_end"] = self.previous_window_end.isoformat()
        return json.dumps(data, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> TrendReport:
        data: dict[str, Any] = json.loads(text)
        end = data.get("previous_window_end")
        return cls(
            status=data["status"],
            themes=tuple(ThemeTrend(**t) for t in data.get("themes", [])),
            previous_pulse_id=data.get("previous_pulse_id"),
            previous_window_end=datetime.fromisoformat(end) if end else None,
            previous_taxonomy_version=data.get("previous_taxonomy_version"),
            previous_review_count=data.get("previous_review_count"),
            notes=tuple(data.get("notes", ())),
        )

    def summary(self) -> dict[str, Any]:
        """Counts and codes only, for the run record."""
        return {
            "status": self.status,
            "themes": {t.theme_id: t.direction for t in self.themes if t.direction},
            "previous_pulse_id": self.previous_pulse_id,
        }


def trend_phrase(trend: ThemeTrend | None) -> str | None:
    """The short wording for a theme line, or None when there is no comparison to show."""
    if trend is None or trend.direction is None:
        return None
    if trend.direction == "new":
        return "new since last pulse"
    if trend.direction == "flat":
        return "flat vs last pulse"
    return f"{trend.direction} {abs(trend.delta_points or 0.0):.1f} pts vs last pulse"


def _direction(delta: float, previous_count: int) -> Direction:
    if previous_count == 0:
        return "new"
    if abs(delta) < FLAT_POINTS:
        return "flat"
    return "up" if delta > 0 else "down"


async def previous_pulse(session: AsyncSession) -> tuple[Pulse, PulseWindow] | None:
    """The latest real pulse and its window. A preview has no window and is never a reference."""
    row = (
        await session.execute(
            select(Pulse, PulseWindow)
            .join(PulseWindow, Pulse.pulse_window_id == PulseWindow.pulse_window_id)
            .where(Pulse.status != "preview")
            .order_by(PulseWindow.window_end.desc())
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row else None


async def compute_trends(
    session: AsyncSession,
    top_themes: Sequence[ThemeCluster],
    review_count: int,
    taxonomy_version: int,
) -> TrendReport:
    previous = await previous_pulse(session)
    if previous is None:
        return TrendReport("baseline", notes=("first_pulse",))
    pulse, window = previous
    base = {
        "previous_pulse_id": pulse.pulse_id,
        "previous_window_end": window.window_end,
        "previous_taxonomy_version": pulse.taxonomy_version,
    }
    if pulse.taxonomy_version != taxonomy_version:
        return TrendReport("not_comparable", notes=("taxonomy_version_changed",), **base)

    previous_total = (
        await session.execute(
            select(func.count())
            .select_from(Review)
            .where(Review.pulse_window_id == window.pulse_window_id)
        )
    ).scalar_one()
    if previous_total == 0 or review_count == 0:
        return TrendReport("not_comparable", notes=("empty_window",), **base)

    rows = await session.execute(
        select(Theme.theme_id, Theme.review_count).where(
            Theme.pulse_window_id == window.pulse_window_id
        )
    )
    # Stored as "<window id>:<taxonomy theme id>" (task 2.12).
    before = {theme_id.split(":", 1)[1]: count for theme_id, count in rows}

    themes = []
    for c in top_themes:
        share = c.count / review_count
        previous_count = before.get(c.theme_id, 0)
        previous_share = previous_count / previous_total
        # Rounded first: the direction must follow the figure that is stored and shown, and
        # float noise (0.9999999999999998 for exactly one point) must not decide the flat band.
        delta = round((share - previous_share) * 100, 2)
        themes.append(
            ThemeTrend(
                c.theme_id,
                c.label,
                c.count,
                round(share, 4),
                previous_count,
                round(previous_share, 4),
                delta,
                _direction(delta, previous_count),
            )
        )
    return TrendReport("compared", tuple(themes), previous_review_count=previous_total, **base)
