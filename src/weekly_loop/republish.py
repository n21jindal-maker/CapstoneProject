"""
republish.py — re-run only the Google steps for a stored pulse (plan task 2.18, arch §10.4).

    result = await Republisher().republish(session, pulse_id, actor="alice")

A run that stored its pulse but failed (or could not confirm) a Docs or Gmail step ends
``partially_published``; a crash between storing and publishing leaves it ``validated``. Both can be
republished. A ``published`` pulse is complete and a ``preview`` was never meant to be published: both are
refused.

Idempotent through the 2.10 and 2.11 rules, which is what makes this safe to run twice:

* **Docs.** A pulse that already has a ``doc_url`` is skipped. The Docs MCP server cannot read a Doc, so an
  earlier attempt that ended ``uncertain`` (the request was sent, no answer came back, the pulse may be in
  the Doc already) is **not** retried on its own: the caller must say the Doc was checked and the marker
  is absent (``docs_confirmed_absent=True``), otherwise ``DocsUncertain``. Any other earlier outcome
  (failed, not configured, never tried) is safe to retry, because the append provably did not land.
* **Gmail.** A pulse that already has a ``gmail_draft_id`` is skipped; otherwise one draft is created.
  Never sent.

The content is exactly what was stored and validated before the first publish; nothing is regenerated.
The run takes its own ``republish`` lock (so two republishes cannot race and double-append) without
blocking the weekly loop, and it never shows up as a weekly run, so the schedule gate is unaffected.
Failures are returned, not raised; a still-incomplete pulse raises an alert.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import Clock, system_clock
from src.core.db import FeeExplainer, Pulse, PulseWindow
from src.core.logging import get_logger
from src.core.runs import PipelineBusy, finish_run, raise_alert, start_run
from src.mcp_integrations.workspace_mcp import McpNotConfigured
from src.weekly_loop.docs_publisher import DocsNotConfigured, DocsPublisher
from src.weekly_loop.gmail_publisher import GmailNotConfigured, GmailPublisher
from src.weekly_loop.publishing import window_label
from src.weekly_loop.validators import ValidationReport

log = get_logger(__name__)

#: The states a pulse can be republished from.
REPUBLISHABLE = ("partially_published", "validated")


class RepublishError(RuntimeError):
    """Base class: the pulse cannot be republished. ``code`` is for the caller (HTTP status, exit code)."""

    code = "republish_error"


class PulseNotFound(RepublishError):  # noqa: N818
    code = "pulse_not_found"


class NotRepublishable(RepublishError):  # noqa: N818
    code = "not_republishable"

    def __init__(self, status: str) -> None:
        super().__init__(f"a {status} pulse cannot be republished")
        self.status = status


class DocsUncertain(RepublishError):  # noqa: N818
    """The last Docs attempt may have landed. Check the Doc, then confirm the marker is absent."""

    code = "docs_uncertain"


@dataclass(frozen=True)
class RepublishResult:
    pulse_id: str
    status: str  # the pulse's status afterwards: published | partially_published
    docs_status: str
    gmail_status: str
    run_id: str

    @property
    def complete(self) -> bool:
        return self.status == "published"

    def summary(self) -> dict[str, Any]:
        return {
            "pulse_id": self.pulse_id,
            "status": self.status,
            "docs": self.docs_status,
            "gmail": self.gmail_status,
            "run_id": self.run_id,
        }


def explainer_text(row: FeeExplainer) -> str:
    """The explainer section as the weekly run published it, rebuilt from the stored row."""
    title = row.fee_topic.replace("_", " ").capitalize()
    sources = row.source_link_1 + (f" | {row.source_link_2}" if row.source_link_2 else "")
    return (
        f"Fee explainer: {title}\n{row.content}\nSources: {sources}\n"
        f"Last checked: {row.last_checked.day} {row.last_checked:%b %Y}"
    )


class Republisher:
    def __init__(
        self,
        docs: DocsPublisher | None = None,
        gmail: GmailPublisher | None = None,
        clock: Clock = system_clock,
    ) -> None:
        self._docs = docs or DocsPublisher()
        self._gmail = gmail or GmailPublisher()
        self._clock = clock

    async def republish(
        self,
        session: AsyncSession,
        pulse_id: str,
        *,
        docs_confirmed_absent: bool = False,
        actor: str | None = None,
    ) -> RepublishResult:
        """
        Raises ``PulseNotFound``, ``NotRepublishable``, ``DocsUncertain`` or ``PipelineBusy`` (another
        republish is running). Anything the Google steps do is returned in the result.
        """
        pulse = await session.get(Pulse, pulse_id)
        if pulse is None:
            raise PulseNotFound(pulse_id)
        if pulse.status not in REPUBLISHABLE or pulse.pulse_window_id is None:
            raise NotRepublishable(pulse.status)
        if pulse.doc_url is None and pulse.docs_status == "uncertain" and not docs_confirmed_absent:
            raise DocsUncertain(
                "the last Docs append may have landed; check the Doc for the pulse marker, then confirm it is absent"
            )

        run = await start_run(session, "republish", "manual", actor, self._clock)  # PipelineBusy
        run_id = run.run_id
        try:
            result = await self._run(session, pulse_id, run_id)
        except Exception:
            await session.rollback()
            await session.refresh(run)
            await finish_run(session, run, "failed", {"pulse_id": pulse_id}, self._clock)
            raise
        await session.refresh(run)
        await finish_run(
            session,
            run,
            "succeeded" if result.complete else "partially_published",
            result.summary(),
            self._clock,
        )
        if not result.complete:
            await raise_alert(
                session,
                "republish_incomplete",
                f"Pulse {pulse_id} is still partially published after a republish: "
                f"docs={result.docs_status}, gmail={result.gmail_status}.",
                "error",
                run,
                self._clock,
            )
        log.info("pulse_republished", category="publish", **result.summary())
        return result

    async def _run(self, session: AsyncSession, pulse_id: str, run_id: str) -> RepublishResult:
        pulse = await session.get(Pulse, pulse_id)
        assert pulse is not None
        window = await session.get(PulseWindow, pulse.pulse_window_id)
        assert window is not None
        label = window_label(window.window_start, window.window_end)
        row = (
            await session.execute(select(FeeExplainer).where(FeeExplainer.pulse_id == pulse_id))
        ).scalar_one_or_none()
        explainer = explainer_text(row) if row is not None else None
        report = ValidationReport()  # validated before it was stored; the content is unchanged

        try:
            docs = await self._docs.publish(
                pulse_id,
                label,
                pulse.content,
                explainer,
                report=report,
                already_published=pulse.doc_url is not None,
            )
            docs_status = docs.status
            if docs.appended:
                pulse.doc_url = docs.doc_url
        except (DocsNotConfigured, McpNotConfigured):
            docs_status = "not_configured"
        pulse.docs_status = docs_status
        await session.commit()

        try:
            gmail = await self._gmail.create_draft(
                pulse_id,
                label,
                pulse.content,
                explainer,
                report=report,
                existing_draft_id=pulse.gmail_draft_id,
            )
            gmail_status = gmail.status
            if gmail.has_draft:
                pulse.gmail_draft_id = gmail.draft_id
        except (GmailNotConfigured, McpNotConfigured):
            gmail_status = "not_configured"
        pulse.gmail_status = gmail_status
        await session.commit()

        complete = docs_status in ("published", "skipped") and gmail_status in (
            "created",
            "skipped",
        )
        pulse.status = "published" if complete else "partially_published"
        if complete:
            pulse.published_at = self._clock.now().replace(tzinfo=None)
        await session.commit()
        return RepublishResult(pulse_id, pulse.status, docs_status, gmail_status, run_id)


__all__ = [
    "DocsUncertain",
    "NotRepublishable",
    "PipelineBusy",
    "PulseNotFound",
    "RepublishError",
    "RepublishResult",
    "Republisher",
    "explainer_text",
]
