"""
weekly_pipeline.py — the weekly loop orchestrator (plan task 2.12, arch §6.2).

    result = await WeeklyPipeline().run(session, trigger="scheduled")
    result.outcome        # published | partially_published | blocked | failed
    result = await WeeklyPipeline().run(session, trigger="manual")
    result.outcome        # preview | blocked | failed   (claims and publishes nothing)

Plain async code, in the order of the architecture's diagram (ADR-1: orchestration is deterministic code,
never an LLM). Each step is a named function whose result is recorded in the run (``result.steps`` and the
counts-only ``PIPELINE_RUN.summary``):

    lock -> corpus check -> fetch -> redact -> store -> window -> label -> top themes -> trends
         -> pulse -> explainer -> validate
         -> persist + claim (one transaction) -> canonical explainer -> Docs -> Gmail

Rules this module keeps:

* **One run at a time.** The ``weekly_loop`` run row is the lock (``PipelineBusy`` if held).
* **Nothing is claimed unless it is published.** The window claim, the pulse, the themes and the
  canonical explainer are written in one savepoint, and only after the validators passed (invariant 5).
  A blocked or failed run claims nothing, so no review is ever stranded in an unpublished window.
* **Content is saved before any Google call.** The pulse is committed first; a Docs or Gmail failure
  leaves a stored pulse with ``doc_url`` / ``gmail_draft_id`` empty, never a lost one (R5). Task 2.18
  re-runs just those steps.
* **Docs and Gmail are independent.** A Docs failure does not stop the draft, and the reverse.
* **Fail closed on the data.** A failed review fetch, an unfinished labelling run (rate limit), a window
  with no review or no theme, or a pulse the model could not write ends the run as ``failed`` with an
  alert; the next trigger resumes (labels are saved). Thin windows (2.16) and the backup source (2.17)
  refine these two cases later.
* **Only scheduled and catch-up runs publish.** A ``manual`` run is a **preview** (task 2.14, decision
  2026-11-29): it fetches, labels, writes and validates exactly like a real run, then keeps the result as
  a ``preview`` pulse and stops. It claims no review, stores no window or theme, makes no explainer
  canonical and calls neither Docs nor Gmail. The next preview, or the published pulse of the window it
  was previewing, replaces it. Two triggers at once are stopped by the run lock (edge-case 2.23), and
  reviews fetched on both days are deduplicated (2.3), so a preview never double-counts.
* **Trends** (task 2.15): each top theme is compared with the latest real pulse by its share of all
  reviews; the first pulse is a ``baseline``; a changed taxonomy version is ``not_comparable``. The
  report is stored on the pulse and its wording is part of the pulse text while the 250 words allow it.
* **Counts only.** The summary, alerts and logs carry counts, codes and identifiers, never review text.

Final status: ``published`` (every step worked), ``partially_published`` (stored, but a Google step
failed or is unconfirmed), ``blocked`` (validators failed), ``failed``, and ``preview`` for a manual run.
The run record uses ``succeeded`` for ``published`` and ``preview``. ``PULSE.status`` follows the run:
``validated`` once stored, then ``published`` or ``partially_published`` (a crash in between stays
``validated``, which is detectable); a blocked run stores no pulse.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import Clock, system_clock
from src.core.config import settings
from src.core.db import FeeExplainer, PipelineRun, Pulse, Theme, ThemeReview
from src.core.logging import get_logger
from src.core.runs import PipelineBusy, finish_run, raise_alert, start_run
from src.core.taxonomy import FEE_THEME, taxonomy
from src.mcp_integrations.workspace_mcp import McpNotConfigured
from src.weekly_loop.clusterer import ClustererUnavailable, ReviewClusterer
from src.weekly_loop.docs_publisher import DocsNotConfigured, DocsPublisher
from src.weekly_loop.fee_explainer import ExplainerOutcome, FeeExplainerGenerator
from src.weekly_loop.gmail_publisher import GmailNotConfigured, GmailPublisher
from src.weekly_loop.publishing import window_label
from src.weekly_loop.pulse_generator import (
    EmptyWindow,
    PulseDraft,
    PulseGenerationFailed,
    PulseGenerator,
    PulseUnavailable,
    count_words,
)
from src.weekly_loop.pulse_window import (
    WindowError,
    claim_window,
    preview_window,
    unclaimed_reviews,
)
from src.weekly_loop.review_backup import usable_backup
from src.weekly_loop.review_fetcher import ReviewFetcher, ReviewFetchError
from src.weekly_loop.review_redactor import redact_reviews
from src.weekly_loop.review_store import store_reviews
from src.weekly_loop.trends import TrendReport, compute_trends
from src.weekly_loop.validators import Validators

log = get_logger(__name__)

Outcome = Literal["published", "partially_published", "preview", "blocked", "failed"]
#: How an outcome is written to PIPELINE_RUN.status (``published`` and ``preview`` are ``succeeded``).
RUN_STATUS: dict[str, str] = {
    "published": "succeeded",
    "preview": "succeeded",
    "partially_published": "partially_published",
    "blocked": "blocked",
    "failed": "failed",
}


@dataclass(frozen=True)
class StepRecord:
    name: str
    status: str  # ok | skipped | failed | blocked
    seconds: float
    detail: dict[str, Any] = field(default_factory=dict)  # counts and codes only


@dataclass(frozen=True)
class PipelineResult:
    outcome: Outcome
    run_id: str
    reason: str | None = None  # why it failed or was blocked (a code, never content)
    pulse_id: str | None = None
    pulse_window_id: str | None = None
    docs_status: str | None = None
    gmail_status: str | None = None
    violations: tuple[str, ...] = ()
    explainer_skipped: str | None = None
    steps: tuple[StepRecord, ...] = ()
    info: dict[str, Any] = field(default_factory=dict)
    trigger: str = "scheduled"

    @property
    def is_preview(self) -> bool:
        return self.outcome == "preview"

    @property
    def stored(self) -> bool:
        """True when the pulse is in the database (published or partially published)."""
        return self.pulse_id is not None

    def summary(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "trigger": self.trigger,
            "reason": self.reason,
            "pulse_id": self.pulse_id,
            "pulse_window_id": self.pulse_window_id,
            "docs": self.docs_status,
            "gmail": self.gmail_status,
            "violations": list(self.violations),
            "explainer_skipped": self.explainer_skipped,
            "steps": [
                {"step": s.name, "status": s.status, "seconds": s.seconds, **s.detail}
                for s in self.steps
            ],
            **self.info,
        }


#: The corpus is stale when no ingestion run finished well within this long (arch §11.3).
CORPUS_MAX_AGE = timedelta(days=7)
_FRESH_INGESTION = ("succeeded", "succeeded_with_failures")


async def corpus_staleness(session: AsyncSession, now: datetime) -> str | None:
    """
    Why the corpus counts as stale, or None when it is fresh. The weekly loop does not stop for a stale
    corpus (the pulse does not need it, the explainer shows its last-checked date); it records
    ``stale_corpus`` and a warning. Stale: no ingestion run, the latest one did not succeed, or it is
    older than 7 days.
    """
    latest = (
        await session.execute(
            select(PipelineRun)
            .where(PipelineRun.pipeline == "ingestion")
            .order_by(PipelineRun.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        return "no_ingestion_run"
    if latest.status not in _FRESH_INGESTION:
        return f"ingestion_{latest.status}"
    if latest.started_at < now - CORPUS_MAX_AGE:
        return "ingestion_older_than_7_days"
    return None


class _Stop(Exception):  # noqa: N818 - internal control flow
    """A step ended the run (failed or blocked) with a reason."""

    def __init__(self, outcome: Outcome, reason: str, **info: Any) -> None:
        super().__init__(reason)
        self.outcome: Outcome = outcome
        self.reason = reason
        self.info = info


class WeeklyPipeline:
    def __init__(
        self,
        *,
        fetcher: ReviewFetcher | None = None,
        clusterer: ReviewClusterer | None = None,
        generator: PulseGenerator | None = None,
        explainer: FeeExplainerGenerator | None = None,
        validators: Validators | None = None,
        docs: DocsPublisher | None = None,
        gmail: GmailPublisher | None = None,
        backup_path: Path | None = None,
        clock: Clock = system_clock,
    ) -> None:
        self._fetcher = fetcher or ReviewFetcher(clock=clock)
        self._clusterer = clusterer or ReviewClusterer()
        self._generator = generator or PulseGenerator()
        self._explainer = explainer or FeeExplainerGenerator()
        self._validators = validators or Validators()
        self._docs = docs or DocsPublisher()
        self._gmail = gmail or GmailPublisher()
        self._backup_path = Path(backup_path or settings.reviews_backup_path)
        self._clock = clock

    # ── Public API ─────────────────────────────────────────────────────────────

    async def run(
        self,
        session: AsyncSession,
        *,
        trigger: Literal["scheduled", "catch_up", "manual"] = "scheduled",
        actor: str | None = None,
    ) -> PipelineResult:
        """
        Run the loop once. Raises ``PipelineBusy`` if another run holds the lock, which also covers a
        double trigger (edge-case 2.23). ``scheduled`` and ``catch_up`` runs publish; a ``manual`` run is a
        **preview** (decision 2026-11-29): the whole pipeline, but it claims nothing, publishes nothing
        and replaces the previous preview.
        """
        if trigger not in ("scheduled", "catch_up", "manual"):
            raise ValueError(f"unknown trigger {trigger!r}")
        publish = trigger != "manual"
        run = await start_run(session, "weekly_loop", trigger, actor, self._clock)
        run_id = run.run_id
        steps: list[StepRecord] = []
        try:
            result = await self._execute(session, run_id, steps, publish=publish, trigger=trigger)
        except _Stop as stop:
            await session.rollback()
            result = PipelineResult(
                stop.outcome,
                run_id,
                stop.reason,
                steps=tuple(steps),
                violations=tuple(stop.info.pop("violations", ())),
                explainer_skipped=stop.info.pop("explainer_skipped", None),
                info=stop.info,
                trigger=trigger,
            )
        except Exception as exc:  # noqa: BLE001 - nothing may leave the lock held
            await session.rollback()
            log.error("weekly_pipeline_crashed", category="weekly_loop", error=type(exc).__name__)
            result = PipelineResult(
                "failed",
                run_id,
                f"unexpected:{type(exc).__name__}",
                steps=tuple(steps),
                trigger=trigger,
            )
        await self._finish(session, run, result)
        return result

    # ── Steps ──────────────────────────────────────────────────────────────────

    async def _execute(
        self,
        session: AsyncSession,
        run_id: str,
        steps: list[StepRecord],
        *,
        publish: bool = True,
        trigger: str = "scheduled",
    ) -> PipelineResult:
        info: dict[str, Any] = {}

        # Ingestion runs an hour earlier on the same schedule; a stale corpus is recorded, not fatal.
        async with _step("corpus", steps) as rec:
            stale = await corpus_staleness(session, self._clock.now())
            rec.update(stale_corpus=stale is not None, reason=stale)
            if stale:
                rec["_status"] = "skipped"
                info["stale_corpus"] = stale

        # fetch -> redact -> store: after this the run's data is in the database and committed.
        # If the Play Store cannot be reached, a newer backup file may stand in (task 2.17).
        async with _step("fetch_store", steps) as rec:
            raw_reviews, fetch_summary = await self._fetch(session, rec, info)
            redacted, rstats = redact_reviews(raw_reviews)
            stored = await store_reviews(session, redacted, clock=self._clock)
            await session.commit()
            rec.update(fetch_summary | {"redacted_out": rstats.reviews_out} | stored.summary())

        # The cut-off is taken after storing, so everything just stored is inside the window.
        cutoff = self._clock.now()
        async with _step("window", steps) as rec:
            try:
                window = await preview_window(session, cutoff)
            except WindowError:
                raise _Stop("failed", "window_error") from None
            reviews = await unclaimed_reviews(session, cutoff)
            rec.update(reviews=len(reviews), is_first=window.is_first)
            info["review_count"] = len(reviews)

        # Themes, trends, pulse and explainer; a window with nothing to report gets a quiet pulse (2.16).
        clustered, trends, draft, outcome = await self._analyse(
            session, reviews, window, steps, info
        )
        explainer = outcome.explainer

        async with _step("validate", steps) as rec:
            report = self._validators.validate(draft, reviews, explainer)
            rec.update(violations=list(report.codes))
            if report.blocked:
                rec["_status"] = "blocked"
                raise _Stop(
                    "blocked",
                    "validation_failed",
                    violations=report.codes,
                    explainer_skipped=outcome.skipped_reason,
                )

        pulse_id = str(uuid.uuid4())

        # A manual run stops here: keep the result as the preview, claim and publish nothing.
        if not publish:
            async with _step("persist_preview", steps) as rec:
                async with session.begin_nested():
                    await self._clear_previews(session)  # this preview replaces the previous one
                    session.add(self._pulse_row(pulse_id, None, "preview", draft, trends))
                    if explainer is not None:
                        session.add(self._explainer_row(pulse_id, explainer, canonical=False))
                await session.commit()
                rec.update(replaced_previous=True, claimed=0)
            return PipelineResult(
                "preview",
                run_id,
                pulse_id=pulse_id,
                explainer_skipped=outcome.skipped_reason,
                steps=tuple(steps),
                info=info
                | {
                    "window_start": window.window_start.isoformat(),
                    "window_end": window.window_end.isoformat(),
                },
                trigger=trigger,
            )

        # persist: claim + pulse + themes + canonical explainer, all or nothing.
        async with _step("persist", steps) as rec:
            async with session.begin_nested():  # a _Stop raised inside rolls the whole claim back
                claimed = await claim_window(session, cutoff)
                if claimed.review_count != len(reviews):
                    raise _Stop("failed", "claim_mismatch")
                await self._clear_previews(session)  # the window they previewed is now published
                self._add_pulse(session, pulse_id, claimed, draft, clustered, trends)
                if explainer is not None:
                    await self._add_canonical(session, pulse_id, explainer)
            await session.commit()
            rec.update(
                claimed=claimed.review_count,
                themes=len(clustered.clusters) if clustered is not None else 0,
            )
        label = window_label(claimed.window_start, claimed.window_end)
        explainer_text = explainer.text if explainer else None

        # Google steps: the pulse is already stored, so a failure here loses nothing.
        pulse = await session.get(Pulse, pulse_id)
        assert pulse is not None
        async with _step("docs", steps) as rec:
            docs_status, doc_url = await self._publish_docs(
                pulse_id, label, draft.text, explainer_text, report
            )
            pulse.docs_status = (
                docs_status  # republish (2.18) reads this: uncertain is never retried blindly
            )
            if doc_url:
                pulse.doc_url = doc_url
            await session.commit()
            rec.update(result=docs_status)
            if docs_status not in ("published", "skipped"):
                rec["_status"] = "failed"
        async with _step("gmail", steps) as rec:
            gmail_status, draft_id = await self._publish_gmail(
                pulse_id, label, draft.text, explainer_text, report, pulse.gmail_draft_id
            )
            pulse.gmail_status = gmail_status
            if draft_id:
                pulse.gmail_draft_id = draft_id
            await session.commit()
            rec.update(result=gmail_status)
            if gmail_status not in ("created", "skipped"):
                rec["_status"] = "failed"

        complete = docs_status in ("published", "skipped") and gmail_status in (
            "created",
            "skipped",
        )
        pulse.status = "published" if complete else "partially_published"
        if complete:
            pulse.published_at = self._clock.now().replace(tzinfo=None)
        await session.commit()
        return PipelineResult(
            "published" if complete else "partially_published",
            run_id,
            None if complete else "google_step_incomplete",
            pulse_id=pulse_id,
            pulse_window_id=claimed.pulse_window_id,
            docs_status=docs_status,
            gmail_status=gmail_status,
            explainer_skipped=outcome.skipped_reason,
            steps=tuple(steps),
            info=info
            | {
                "window_start": claimed.window_start.isoformat(),
                "window_end": claimed.window_end.isoformat(),
            },
            trigger=trigger,
        )

    async def _fetch(
        self, session: AsyncSession, rec: dict[str, Any], info: dict[str, Any]
    ) -> tuple[Sequence[Any], dict[str, Any]]:
        """The Play Store reviews, or, when it cannot be reached, a backup that is newer than the last
        successful fetch. Without either the run fails closed (``fetch_failed``)."""
        try:
            fetched = await self._fetcher.fetch(session)
        except ReviewFetchError:
            backup, why = await usable_backup(session, self._backup_path, self._clock.now())
            if backup is None:
                rec["backup"] = why
                raise _Stop("failed", "fetch_failed", backup=why) from None
            info["degraded_source"] = "backup"
            info["backup_saved_at"] = backup.saved_at.isoformat()
            rec["_status"] = "skipped"
            return backup.reviews, {"source": "backup", "fetched": len(backup.reviews)}
        return fetched.reviews, fetched.summary()

    async def _analyse(
        self,
        session: AsyncSession,
        reviews: Sequence[Any],
        window: Any,
        steps: list[StepRecord],
        info: dict[str, Any],
    ) -> tuple[Any, TrendReport | None, PulseDraft, ExplainerOutcome]:
        """Cluster, compare with last time, write the pulse and the explainer."""
        clustered = None
        if reviews:
            async with _step("cluster", steps) as rec:
                try:
                    clustered = await self._clusterer.cluster(
                        session,
                        reviews,
                        window.window_start,
                        window.window_end,
                        checkpoint=session.commit,
                    )
                except ClustererUnavailable:
                    raise _Stop("failed", "clusterer_unavailable") from None
                await session.commit()
                rec.update(
                    top_themes=len(clustered.top_themes),
                    other_share=round(clustered.other_share, 3),
                    taxonomy_review=clustered.taxonomy_review,
                )
                if (
                    clustered.incomplete
                ):  # rate limit mid-run: labels are saved, the next trigger resumes
                    raise _Stop("failed", f"labelling_incomplete:{clustered.stats.stopped_reason}")
                info["taxonomy_review"] = clustered.taxonomy_review

        # Nothing to report (edge-cases 2.2 and 2.10): no review at all, or none that fits a reportable
        # theme. The pulse says so, by code, and is still published; no explainer, nothing padded.
        quiet = "no_reviews" if not reviews else None
        if clustered is not None and not clustered.top_themes:
            quiet = "no_themes"
        if quiet is not None:
            async with _step("quiet", steps) as rec:
                version = clustered.taxonomy_version if clustered is not None else taxonomy.version
                draft = self._generator.generate_quiet(window, quiet, taxonomy_version=version)
                rec.update(reason=quiet, words=draft.word_count)
                info["quiet"] = quiet
            return clustered, None, draft, ExplainerOutcome(None, skipped_reason="quiet_window")

        # Week-on-week comparison with the latest real pulse (a preview is never the reference).
        async with _step("trends", steps) as rec:
            trends = await compute_trends(
                session, clustered.top_themes, window.review_count, clustered.taxonomy_version
            )
            rec.update(trends.summary())
            info["trend_status"] = trends.status

        async with _step("pulse", steps) as rec:
            try:
                draft = await self._generator.generate(
                    clustered,
                    reviews,
                    window,
                    previous_taxonomy_version=trends.previous_taxonomy_version,
                    trends=trends,
                )
            except EmptyWindow:
                raise _Stop("failed", "no_reportable_theme") from None
            except PulseUnavailable:
                raise _Stop("failed", "pulse_unavailable") from None
            except PulseGenerationFailed as exc:
                raise _Stop("failed", f"pulse_generation_failed:{exc}") from None
            rec.update(words=draft.word_count, tokens=draft.tokens, model=draft.model)

        async with _step("explainer", steps) as rec:
            outcome = await self._explainer.generate(clustered.top_fee_confusion)
            rec.update(
                fee_topic=outcome.fee_topic,
                skipped=outcome.skipped_reason,
                fallback=outcome.explainer.fallback_reason if outcome.explainer else None,
            )
            if outcome.skipped_reason:
                rec["_status"] = "skipped"
        return clustered, trends, draft, outcome

    # ── Persistence ────────────────────────────────────────────────────────────

    @staticmethod
    def _pulse_row(pulse_id, window_id, status, draft, trends) -> Pulse:
        return Pulse(
            pulse_id=pulse_id,
            pulse_window_id=window_id,
            status=status,
            taxonomy_version=draft.taxonomy_version,
            trend_json=trends.to_json() if trends is not None else None,
            content=draft.text,
            word_count=count_words(draft.text),
        )

    @staticmethod
    async def _clear_previews(session: AsyncSession) -> None:
        """Delete every preview pulse and its (never canonical) explainer: a new preview, or the
        published pulse of the window they were previewing, replaces them."""
        previews = select(Pulse.pulse_id).where(Pulse.status == "preview")
        await session.execute(
            delete(FeeExplainer).where(
                FeeExplainer.pulse_id.in_(previews), FeeExplainer.is_canonical.is_(False)
            )
        )
        await session.execute(delete(Pulse).where(Pulse.status == "preview"))

    def _add_pulse(self, session, pulse_id, claimed, draft, clustered, trends) -> None:
        session.add(self._pulse_row(pulse_id, claimed.pulse_window_id, "validated", draft, trends))
        top = {c.theme_id for c in clustered.top_themes} if clustered is not None else set()
        for c in clustered.clusters if clustered is not None else ():
            subtopic_of = {rid: sub for sub, rids in c.subtopic_review_ids.items() for rid in rids}
            row_id = f"{claimed.pulse_window_id}:{c.theme_id}"
            session.add(
                Theme(
                    theme_id=row_id,
                    label=c.label,
                    pulse_window_id=claimed.pulse_window_id,
                    review_count=c.count,
                    window_start=claimed.window_start,
                    window_end=claimed.window_end,
                    is_top_theme=c.theme_id in top,
                    is_fee_theme=c.theme_id == FEE_THEME,
                )
            )
            session.add_all(
                ThemeReview(theme_id=row_id, synthetic_review_id=rid, subtopic=subtopic_of.get(rid))
                for rid in c.review_ids
            )

    def _explainer_row(self, pulse_id, explainer, *, canonical: bool) -> FeeExplainer:
        now = self._clock.now().replace(tzinfo=None)
        return FeeExplainer(
            pulse_id=pulse_id,
            fee_topic=explainer.fee_topic,
            content="\n".join(f"- {b}" for b in explainer.bullets),
            bullet_count=len(explainer.bullets),
            source_link_1=explainer.sources[0],
            source_link_2=explainer.sources[1] if len(explainer.sources) > 1 else None,
            last_checked=explainer.last_checked,
            is_canonical=canonical,
            published_at=now if canonical else None,
        )

    async def _add_canonical(self, session: AsyncSession, pulse_id: str, explainer) -> None:
        """Publish the explainer as canonical for its fee topic; the previous one is retired."""
        now = self._clock.now().replace(tzinfo=None)
        await session.execute(
            update(FeeExplainer)
            .where(
                FeeExplainer.fee_topic == explainer.fee_topic, FeeExplainer.is_canonical.is_(True)
            )
            .values(is_canonical=False, retired_at=now)
        )
        session.add(self._explainer_row(pulse_id, explainer, canonical=True))

    # ── Google steps ───────────────────────────────────────────────────────────

    async def _publish_docs(self, pulse_id, label, pulse_text, explainer_text, report):
        try:
            result = await self._docs.publish(
                pulse_id, label, pulse_text, explainer_text, report=report
            )
        except (DocsNotConfigured, McpNotConfigured):
            return "not_configured", None
        return result.status, (result.doc_url if result.appended else None)

    async def _publish_gmail(self, pulse_id, label, pulse_text, explainer_text, report, existing):
        try:
            result = await self._gmail.create_draft(
                pulse_id,
                label,
                pulse_text,
                explainer_text,
                report=report,
                existing_draft_id=existing,
            )
        except (GmailNotConfigured, McpNotConfigured):
            return "not_configured", None
        return result.status, (result.draft_id if result.has_draft else None)

    # ── Finish ─────────────────────────────────────────────────────────────────

    async def _finish(self, session: AsyncSession, run, result: PipelineResult) -> None:
        await session.refresh(
            run
        )  # a rollback expired it; reading it lazily would need a sync load
        await finish_run(session, run, RUN_STATUS[result.outcome], result.summary(), self._clock)
        if result.outcome in ("published", "preview"):
            log.info(
                "weekly_pipeline_done",
                category="weekly_loop",
                outcome=result.outcome,
                pulse_id=result.pulse_id,
            )
        else:
            code, message = _alert_for(result)
            # A failed preview is worth a look but is not a missed publication.
            severity = "warning" if result.trigger == "manual" else "error"
            await raise_alert(session, code, message, severity, run, self._clock)
            log.warning(
                "weekly_pipeline_not_published",
                category="weekly_loop",
                outcome=result.outcome,
                reason=result.reason,
            )
        if result.info.get("degraded_source"):
            await raise_alert(
                session,
                "degraded_source",
                "The Play Store fetch failed; this run used the backup file saved at "
                f"{result.info.get('backup_saved_at')}.",
                "warning",
                run,
                self._clock,
            )
        if result.info.get("stale_corpus"):
            await raise_alert(
                session,
                "stale_corpus",
                f"The corpus may be stale ({result.info['stale_corpus']}); the explainer's last-checked date shows it.",
                "warning",
                run,
                self._clock,
            )
        if result.info.get("taxonomy_review"):
            await raise_alert(
                session,
                "taxonomy_review",
                "Too many reviews fell into 'other': new themes may be hiding there.",
                "warning",
                run,
                self._clock,
            )


def _alert_for(result: PipelineResult) -> tuple[str, str]:
    if result.outcome == "blocked":
        return "validation_blocked", "Validators failed: " + ", ".join(result.violations)
    if result.outcome == "partially_published":
        return (
            "publish_partial",
            f"Pulse {result.pulse_id} is stored; docs={result.docs_status}, gmail={result.gmail_status}. "
            "Re-run publish for this pulse (task 2.18).",
        )
    return "pipeline_failed", f"Weekly run failed: {result.reason}"


class _step:  # noqa: N801 - used as ``async with _step(...) as rec``
    """Times a step and records it. ``rec`` is a dict of counts; ``rec['_status']`` overrides ok."""

    def __init__(self, name: str, steps: list[StepRecord]) -> None:
        self._name, self._steps = name, steps
        self._rec: dict[str, Any] = {}
        self._t0 = 0.0

    async def __aenter__(self) -> dict[str, Any]:
        self._t0 = time.perf_counter()
        return self._rec

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        status = self._rec.pop("_status", "ok")
        if exc is not None:
            status = "blocked" if isinstance(exc, _Stop) and exc.outcome == "blocked" else "failed"
        self._steps.append(
            StepRecord(
                self._name, status, round(time.perf_counter() - self._t0, 3), dict(self._rec)
            )
        )
        return False


__all__ = ["PipelineBusy", "PipelineResult", "StepRecord", "WeeklyPipeline"]
