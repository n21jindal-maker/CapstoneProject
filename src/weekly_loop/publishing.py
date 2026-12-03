"""
publishing.py — pieces shared by the Docs publisher (2.10) and the Gmail draft creator (2.11).

Nothing is published unless the validators (2.9) passed: both publishers take the ``ValidationReport``
and refuse a blocked one, so a caller cannot publish by forgetting the check.
"""

from __future__ import annotations

from datetime import datetime

from src.weekly_loop.pulse_generator import _fmt
from src.weekly_loop.validators import ValidationReport


class PublishBlocked(RuntimeError):  # noqa: N818
    """The validators found a violation: nothing is published."""

    def __init__(self, report: ValidationReport) -> None:
        super().__init__(f"validation failed: {', '.join(report.codes)}")
        self.report = report


def require_valid(report: ValidationReport) -> None:
    if report.blocked:
        raise PublishBlocked(report)


def window_label(window_start: datetime, window_end: datetime) -> str:
    """``24 Nov 2026 to 1 Dec 2026`` (IST dates), as in the pulse header."""
    return f"{_fmt(window_start)} to {_fmt(window_end)}"


def content_block(pulse_text: str, explainer_text: str | None) -> str:
    """The pulse section followed by the explainer section (arch §6.2 doc layout)."""
    parts = [pulse_text.strip()]
    if explainer_text:
        parts.append(explainer_text.strip())
    return "\n\n".join(parts)
