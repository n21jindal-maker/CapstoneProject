"""Weekly loop orchestrator (task 2.12): the whole loop with fakes at the edges, real logic inside."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from src.core.clock import FrozenClock
from src.core.config import settings
from src.core.db import (
    Alert,
    FeeExplainer,
    PipelineRun,
    Pulse,
    PulseWindow,
    Review,
    Theme,
    ThemeReview,
)
from src.core.runs import PipelineBusy, start_run
from src.mcp_integrations.workspace_mcp import TOOL_DOCS_APPEND, TOOL_GMAIL_DRAFT
from src.weekly_loop.clusterer import ClassifyStats
from src.weekly_loop.docs_publisher import DocsPublisher
from src.weekly_loop.fee_explainer import ExplainerOutcome
from src.weekly_loop.gmail_publisher import GmailPublisher
from src.weekly_loop.pulse_generator import PulseGenerator
from src.weekly_loop.review_fetcher import RawReview, ReviewFetchError, ReviewFetchResult
from src.weekly_loop.validators import ValidationReport, Validators, Violation
from src.weekly_loop.weekly_pipeline import WeeklyPipeline
from tests.unit.test_publishers import FakeClient, appended, drafted, failed, no_sleep
from tests.unit.test_pulse_generator import END, GOOD_ACTIONS, Model, three_themes
from tests.unit.test_validators import REGISTRY, _explainer, _store

GOOD_REPLY = "Q1|1\nQ2|1\nQ3|1\n" + GOOD_ACTIONS


class FakeFetcher:
    def __init__(self, reviews=(), error: Exception | None = None) -> None:
        self.reviews, self.error, self.calls = tuple(reviews), error, 0

    async def fetch(self, session):
        self.calls += 1
        if self.error:
            raise self.error
        return ReviewFetchResult(self.reviews, "incremental", END, pages=1)


class FakeClusterer:
    def __init__(self, result, error: Exception | None = None) -> None:
        self.result, self.error = result, error

    async def cluster(self, session, reviews, start, end, *, checkpoint=None):
        if self.error:
            raise self.error
        return self.result


class FakeExplainer:
    def __init__(self, outcome: ExplainerOutcome) -> None:
        self.outcome = outcome

    async def generate(self, fee):
        return self.outcome


class SpyValidators:
    def __init__(self, report: ValidationReport) -> None:
        self.report = report

    def validate(self, draft, reviews, explainer=None):
        return self.report


def build(
    result,
    *,
    fetcher=None,
    model=None,
    explainer=None,
    validators=None,
    docs_client=None,
    gmail_client=None,
    clusterer=None,
    docs_id="doc1",
    to="team@example.com",
    clock=None,
):
    docs_client = docs_client or FakeClient(appended())
    gmail_client = gmail_client or FakeClient(drafted("draft-7"))
    pipe = WeeklyPipeline(
        fetcher=fetcher or FakeFetcher(),
        clusterer=clusterer or FakeClusterer(result),
        generator=PulseGenerator(model or Model(GOOD_REPLY), sleep=no_sleep),
        explainer=explainer or FakeExplainer(ExplainerOutcome("exit_load", _explainer())),
        validators=validators or Validators(store=_store(), registry=REGISTRY),
        docs=DocsPublisher(docs_client, document_id=docs_id, sleep=no_sleep),
        gmail=GmailPublisher(gmail_client, recipients=to, subject="Weekly Pulse", sleep=no_sleep),
        clock=clock or FrozenClock(END),
    )
    return pipe, docs_client, gmail_client


async def count(session, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def claimed_reviews(session) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(Review).where(Review.pulse_window_id.is_not(None))
        )
    ).scalar_one()


async def run_row(session) -> PipelineRun:
    return (
        await session.execute(select(PipelineRun).where(PipelineRun.pipeline == "weekly_loop"))
    ).scalar_one()


async def alert_codes(session) -> list[str]:
    return [a.code for a in (await session.execute(select(Alert))).scalars()]


@pytest.fixture
async def week(db_session):
    result, reviews = await three_themes(db_session)
    await add_ingestion(db_session)  # a fresh corpus, so only the tests that want a warning get one
    await db_session.commit()
    return result, reviews


async def add_ingestion(session, status="succeeded", age=timedelta(hours=1)):
    session.add(
        PipelineRun(
            pipeline="ingestion",
            trigger="scheduled",
            status=status,
            started_at=END - age,
            finished_at=END - age + timedelta(minutes=10),
        )
    )
    await session.flush()


class TestPublished:
    async def test_the_whole_loop(self, db_session, week):
        result, reviews = week
        pipe, docs, gmail = build(result)
        r = await pipe.run(db_session)

        assert r.outcome == "published" and r.stored and r.reason is None
        assert [s.name for s in r.steps] == [
            "corpus",
            "fetch_store",
            "window",
            "cluster",
            "trends",
            "pulse",
            "explainer",
            "validate",
            "persist",
            "docs",
            "gmail",
        ]
        assert all(s.status == "ok" for s in r.steps)

        pulse = (await db_session.execute(select(Pulse))).scalar_one()
        assert pulse.pulse_id == r.pulse_id and pulse.pulse_window_id == r.pulse_window_id
        assert pulse.doc_url == "https://docs.google.com/document/d/doc1/edit"
        assert pulse.gmail_draft_id == "draft-7" and pulse.published_at is not None
        assert "Top themes" in pulse.content and pulse.word_count <= 250

        assert await claimed_reviews(db_session) == len(reviews)
        window = (await db_session.execute(select(PulseWindow))).scalar_one()
        assert window.is_manual is False

        themes = list((await db_session.execute(select(Theme))).scalars())
        assert len(themes) == 3 and sum(t.is_top_theme for t in themes) == 3
        assert sum(t.is_fee_theme for t in themes) == 1
        assert await count(db_session, ThemeReview) == len(reviews)

        canon = (await db_session.execute(select(FeeExplainer))).scalar_one()
        assert canon.is_canonical and canon.retired_at is None and canon.bullet_count == 2
        assert canon.source_link_2 and canon.last_checked == date(2026, 11, 20)

        run = await run_row(db_session)
        assert run.status == "succeeded" and run.finished_at is not None
        summary = json.loads(run.summary)
        assert summary["outcome"] == "published" and summary["pulse_id"] == pulse.pulse_id
        assert (
            "brokerage charges are far too high" not in run.summary
        )  # counts only, no review text
        assert await alert_codes(db_session) == []

    async def test_docs_and_gmail_get_the_pulse_and_only_safe_tools_run(self, db_session, week):
        result, _ = week
        pipe, docs, gmail = build(result)
        r = await pipe.run(db_session)
        ((dname, dargs),) = docs.calls
        ((gname, gargs),) = gmail.calls
        assert (dname, gname) == (TOOL_DOCS_APPEND, TOOL_GMAIL_DRAFT)
        assert f"Pulse {r.pulse_id} · " in dargs["content"] and "Top themes" in dargs["content"]
        assert "Fee explainer" in dargs["content"] and "Fee explainer" in gargs["body"]

    async def test_fetched_reviews_are_redacted_before_they_are_stored(self, db_session, week):
        result, _ = week
        raw = RawReview(
            "hash-new", 1, date(2026, 11, 29), END, "my number is 9876543210 and charges are huge"
        )
        pipe, _, _ = build(result, fetcher=FakeFetcher([raw]))
        r = await pipe.run(db_session)
        assert r.outcome == "published"
        stored = (
            await db_session.execute(select(Review).where(Review.hashed_store_id == "hash-new"))
        ).scalar_one()
        assert (
            "9876543210" not in stored.text_redacted and stored.pulse_window_id == r.pulse_window_id
        )

    async def test_a_new_canonical_retires_the_previous_one(self, db_session, week):
        result, _ = week
        db_session.add(
            FeeExplainer(
                fee_topic="exit_load",
                content="- old",
                bullet_count=1,
                source_link_1="https://groww.in/x",
                last_checked=date(2026, 1, 1),
                is_canonical=True,
            )
        )
        await db_session.commit()
        pipe, _, _ = build(result)
        await pipe.run(db_session)
        rows = list((await db_session.execute(select(FeeExplainer))).scalars())
        assert sorted(r.is_canonical for r in rows) == [False, True]
        assert next(r for r in rows if not r.is_canonical).retired_at is not None

    async def test_no_explainer_still_publishes(self, db_session, week):
        result, _ = week
        skipped = FakeExplainer(
            ExplainerOutcome("brokerage", skipped_reason="explainer_not_covered")
        )
        pipe, docs, _ = build(result, explainer=skipped)
        r = await pipe.run(db_session)
        assert r.outcome == "published" and r.explainer_skipped == "explainer_not_covered"
        assert await count(db_session, FeeExplainer) == 0
        assert "Fee explainer" not in docs.calls[0][1]["content"]
        assert next(s for s in r.steps if s.name == "explainer").status == "skipped"


class TestBlocked:
    async def test_validator_failure_claims_nothing_and_publishes_nothing(self, db_session, week):
        result, _ = week
        report = ValidationReport((Violation("pulse", "quote_not_verbatim"),))
        pipe, docs, gmail = build(result, validators=SpyValidators(report))
        r = await pipe.run(db_session)

        assert r.outcome == "blocked" and r.reason == "validation_failed"
        assert r.violations == ("pulse:quote_not_verbatim",) and not r.stored
        assert await claimed_reviews(db_session) == 0
        for model in (PulseWindow, Pulse, Theme, FeeExplainer):
            assert await count(db_session, model) == 0
        assert docs.calls == [] and gmail.calls == []
        assert (await run_row(db_session)).status == "blocked"
        assert await alert_codes(db_session) == ["validation_blocked"]
        assert next(s for s in r.steps if s.name == "validate").status == "blocked"

    async def test_real_validators_block_a_pulse_with_a_bad_theme(self, db_session, week):
        result, _ = week
        broken = replace(
            result,
            top_themes=(replace(result.top_themes[0], review_ids=()),) + result.top_themes[1:],
        )
        pipe, docs, _ = build(result, clusterer=FakeClusterer(broken))
        r = await pipe.run(db_session)
        assert r.outcome == "blocked" and "pulse:theme_without_review_ids" in r.violations
        assert docs.calls == [] and await claimed_reviews(db_session) == 0

    async def test_a_blocked_run_leaves_the_reviews_for_the_next_run(self, db_session, week):
        result, reviews = week
        report = ValidationReport((Violation("pulse", "too_long"),))
        await build(result, validators=SpyValidators(report))[0].run(db_session)
        r = await build(result)[0].run(db_session)  # next trigger, validators fine
        assert r.outcome == "published" and await claimed_reviews(db_session) == len(reviews)


class TestPartial:
    async def test_docs_failure_keeps_the_pulse_and_still_drafts(self, db_session, week):
        result, _ = week
        docs = FakeClient(failed(TOOL_DOCS_APPEND, "AUTHENTICATION_REQUIRED"))
        pipe, _, gmail = build(result, docs_client=docs)
        r = await pipe.run(db_session)
        assert r.outcome == "partially_published" and r.docs_status == "failed"
        assert r.gmail_status == "created" and r.stored
        pulse = (await db_session.execute(select(Pulse))).scalar_one()
        assert (
            pulse.doc_url is None
            and pulse.gmail_draft_id == "draft-7"
            and pulse.published_at is None
        )
        assert await claimed_reviews(db_session) > 0  # content is stored and claimed
        assert (await run_row(db_session)).status == "partially_published"
        assert await alert_codes(db_session) == ["publish_partial"]
        assert len(gmail.calls) == 1

    async def test_gmail_failure_keeps_the_doc_link(self, db_session, week):
        result, _ = week
        gmail = FakeClient(failed(TOOL_GMAIL_DRAFT, "INVALID_RECIPIENT"))
        pipe, _, _ = build(result, gmail_client=gmail)
        r = await pipe.run(db_session)
        pulse = (await db_session.execute(select(Pulse))).scalar_one()
        assert r.outcome == "partially_published" and r.gmail_status == "failed"
        assert pulse.doc_url and pulse.gmail_draft_id is None and pulse.published_at is None

    async def test_unconfirmed_append_is_partial_not_published(self, db_session, week):
        from src.mcp_integrations.workspace_mcp import McpTransportError

        result, _ = week
        docs = FakeClient(McpTransportError("timeout", maybe_applied=True))
        pipe, docs_client, _ = build(result, docs_client=docs)
        r = await pipe.run(db_session)
        assert r.outcome == "partially_published" and r.docs_status == "uncertain"
        assert len(docs_client.calls) == 1  # never retried blindly

    async def test_missing_configuration_is_a_partial_run(self, db_session, week, monkeypatch):
        monkeypatch.setattr(settings, "google_docs_document_id", "")
        result, _ = week
        pipe, docs, gmail = build(result, docs_id="", to="")
        r = await pipe.run(db_session)
        assert r.outcome == "partially_published"
        assert (r.docs_status, r.gmail_status) == ("not_configured", "not_configured")
        assert docs.calls == [] and gmail.calls == [] and r.stored


class TestFailures:
    async def test_fetch_failure_fails_closed(self, db_session, week):
        result, _ = week
        pipe, docs, _ = build(result, fetcher=FakeFetcher(error=ReviewFetchError("blocked")))
        r = await pipe.run(db_session)
        assert r.outcome == "failed" and r.reason == "fetch_failed"
        assert await claimed_reviews(db_session) == 0 and docs.calls == []
        assert await alert_codes(db_session) == ["pipeline_failed"]

    async def test_no_reviews_means_no_pulse(self, db_session):
        result = SimpleNamespace()
        pipe, docs, _ = build(result)
        r = await pipe.run(db_session)
        assert r.outcome == "failed" and r.reason == "empty_window" and docs.calls == []

    async def test_unfinished_labelling_resumes_next_time(self, db_session, week):
        result, _ = week
        partial = replace(
            result, stats=ClassifyStats(incomplete=True, stopped_reason="daily_limit")
        )
        pipe, docs, _ = build(result, clusterer=FakeClusterer(partial))
        r = await pipe.run(db_session)
        assert r.outcome == "failed" and r.reason == "labelling_incomplete:daily_limit"
        assert await claimed_reviews(db_session) == 0 and docs.calls == []

    async def test_pulse_the_model_cannot_write_is_a_failure(self, db_session, week):
        result, _ = week
        pipe, docs, _ = build(result, model=Model("nonsense"))
        r = await pipe.run(db_session)
        assert r.outcome == "failed" and r.reason.startswith("pulse_generation_failed")
        assert await claimed_reviews(db_session) == 0 and docs.calls == []

    async def test_an_unexpected_error_still_releases_the_lock(self, db_session, week):
        result, _ = week
        pipe, _, _ = build(result, clusterer=FakeClusterer(result, error=RuntimeError("boom")))
        r = await pipe.run(db_session)
        assert r.outcome == "failed" and r.reason == "unexpected:RuntimeError"
        assert (await run_row(db_session)).status == "failed"
        again, _, _ = build(result)
        assert (await again.run(db_session)).outcome == "published"  # lock was released

    async def test_a_failed_claim_check_rolls_everything_back(self, db_session, week):
        result, _ = week
        pipe, docs, _ = build(result)
        real = pipe._generator.generate

        async def late_review(*a, **k):  # a review lands after the window was previewed
            draft = await real(*a, **k)
            db_session.add(
                Review(
                    synthetic_review_id="rev-late",
                    hashed_store_id="h-late",
                    rating=1,
                    text_redacted="late review about charges",
                    review_date=date(2026, 11, 29),
                    ingested_on=END,
                )
            )
            await db_session.flush()
            return draft

        pipe._generator.generate = late_review
        r = await pipe.run(db_session)
        assert r.outcome == "failed" and r.reason == "claim_mismatch"
        assert await claimed_reviews(db_session) == 0 and await count(db_session, Pulse) == 0
        assert await count(db_session, PulseWindow) == 0 and docs.calls == []


class TestLockAndTriggers:
    async def test_a_second_run_is_refused_while_one_is_running(self, db_session, week):
        result, _ = week
        await start_run(db_session, "weekly_loop", "scheduled")
        pipe, docs, _ = build(result)
        with pytest.raises(PipelineBusy):
            await pipe.run(db_session)
        assert docs.calls == []

    async def test_an_unknown_trigger_is_refused(self, db_session, week):
        result, _ = week
        pipe, docs, _ = build(result)
        with pytest.raises(ValueError):
            await pipe.run(db_session, trigger="whenever")  # type: ignore[arg-type]
        weekly = (
            select(func.count())
            .select_from(PipelineRun)
            .where(PipelineRun.pipeline == "weekly_loop")
        )
        assert docs.calls == [] and (await db_session.execute(weekly)).scalar_one() == 0

    async def test_catch_up_runs_publish(self, db_session, week):
        result, _ = week
        r = await build(result)[0].run(db_session, trigger="catch_up", actor="scheduler")
        assert r.outcome == "published"
        run = await run_row(db_session)
        assert run.trigger == "catch_up" and run.actor == "scheduler"

    async def test_taxonomy_review_raises_a_warning_alert(self, db_session, week):
        result, _ = week
        flagged = replace(result, taxonomy_review=True)
        await build(result, clusterer=FakeClusterer(flagged))[0].run(db_session)
        assert await alert_codes(db_session) == ["taxonomy_review"]


class TestCorpusFreshness:
    """A stale corpus never stops the loop: it is recorded and warned about (plan 2.13, arch §11.3)."""

    async def _run(self, db_session, week, ingestion=None):
        result, _ = week
        if ingestion is not None:
            from sqlalchemy import delete

            await db_session.execute(delete(PipelineRun))
            if ingestion != "none":
                status, age = ingestion
                await add_ingestion(db_session, status, age)
            await db_session.commit()
        return await build(result)[0].run(db_session)

    async def test_fresh_corpus_has_no_warning(self, db_session, week):
        r = await self._run(db_session, week)
        assert r.outcome == "published" and "stale_corpus" not in r.info
        assert next(s for s in r.steps if s.name == "corpus").status == "ok"
        assert await alert_codes(db_session) == []

    async def test_a_succeeded_with_failures_ingestion_still_counts_as_fresh(
        self, db_session, week
    ):
        r = await self._run(db_session, week, ("succeeded_with_failures", timedelta(days=2)))
        assert "stale_corpus" not in r.info

    @pytest.mark.parametrize(
        ("ingestion", "reason"),
        [
            ("none", "no_ingestion_run"),
            (("failed", timedelta(hours=1)), "ingestion_failed"),
            (("abandoned", timedelta(hours=1)), "ingestion_abandoned"),
            (("succeeded", timedelta(days=8)), "ingestion_older_than_7_days"),
        ],
    )
    async def test_stale_corpus_is_recorded_and_the_run_continues(
        self, db_session, week, ingestion, reason
    ):
        r = await self._run(db_session, week, ingestion)
        assert r.outcome == "published"  # the pulse does not need the corpus
        assert r.info["stale_corpus"] == reason
        corpus = next(s for s in r.steps if s.name == "corpus")
        assert corpus.status == "skipped" and corpus.detail == {
            "stale_corpus": True,
            "reason": reason,
        }
        assert await alert_codes(db_session) == ["stale_corpus"]
        assert reason in (await run_row(db_session)).summary

    async def test_only_the_latest_ingestion_counts(self, db_session, week):
        await add_ingestion(
            db_session, "failed", timedelta(days=9)
        )  # old failure, newer success exists
        await db_session.commit()
        assert "stale_corpus" not in (await build(week[0])[0].run(db_session)).info


NEXT_WEEK = END + timedelta(days=7)


async def second_week(session, shape):
    """Reviews for the next window; shape = {theme: how many}. Returns (result, reviews)."""
    from tests.unit.test_pulse_generator import add_reviews, result_for, text_of

    groups = {}
    for theme, n in shape.items():
        groups[theme] = await add_reviews(
            session, theme, [(1, 1, text_of(10, f"{theme[:3]}{i}")) for i in range(n)]
        )
    await session.commit()
    return result_for(groups)


class TestPreview:
    """A manual run is a preview: the whole pipeline, but nothing is claimed or published (2.14)."""

    async def test_a_preview_stores_a_pulse_and_claims_nothing(self, db_session, week):
        result, _ = week
        pipe, docs, gmail = build(result)
        r = await pipe.run(db_session, trigger="manual", actor="alice")

        assert (
            r.outcome == "preview" and r.is_preview and r.trigger == "manual" and r.reason is None
        )
        assert [s.name for s in r.steps][-1] == "persist_preview"
        assert not {"persist", "docs", "gmail"} & {s.name for s in r.steps}
        assert docs.calls == [] and gmail.calls == []

        pulse = (await db_session.execute(select(Pulse))).scalar_one()
        assert pulse.pulse_id == r.pulse_id and pulse.status == "preview"
        assert pulse.pulse_window_id is None and pulse.published_at is None
        assert pulse.doc_url is None and pulse.gmail_draft_id is None
        assert pulse.taxonomy_version == 2 and "Top themes" in pulse.content

        assert await claimed_reviews(db_session) == 0
        for model in (PulseWindow, Theme, ThemeReview):
            assert await count(db_session, model) == 0
        run = await run_row(db_session)
        assert run.status == "succeeded" and run.trigger == "manual" and run.actor == "alice"
        assert json.loads(run.summary)["outcome"] == "preview"
        assert await alert_codes(db_session) == []

    async def test_the_previews_explainer_is_kept_but_never_canonical(self, db_session, week):
        result, _ = week
        r = await build(result)[0].run(db_session, trigger="manual")
        row = (await db_session.execute(select(FeeExplainer))).scalar_one()
        assert row.pulse_id == r.pulse_id and not row.is_canonical and row.published_at is None

    async def test_a_preview_leaves_the_existing_canonical_alone(self, db_session, week):
        result, _ = week
        db_session.add(
            FeeExplainer(
                fee_topic="exit_load",
                content="- old",
                bullet_count=1,
                source_link_1="https://groww.in/x",
                last_checked=date(2026, 1, 1),
                is_canonical=True,
            )
        )
        await db_session.commit()
        await build(result)[0].run(db_session, trigger="manual")
        rows = {r.content: r for r in (await db_session.execute(select(FeeExplainer))).scalars()}
        assert rows["- old"].is_canonical and rows["- old"].retired_at is None

    async def test_a_second_preview_replaces_the_first_over_the_same_reviews(
        self, db_session, week
    ):
        result, reviews = week
        first = await build(result)[0].run(db_session, trigger="manual")
        second = await build(result)[0].run(db_session, trigger="manual")
        assert first.pulse_id != second.pulse_id
        pulses = list((await db_session.execute(select(Pulse))).scalars())
        assert [p.pulse_id for p in pulses] == [second.pulse_id]  # one preview, never two
        explainers = list((await db_session.execute(select(FeeExplainer))).scalars())
        assert [e.pulse_id for e in explainers] == [second.pulse_id]
        assert second.info["review_count"] == first.info["review_count"] == len(reviews)

    async def test_reviews_fetched_on_both_days_are_not_double_counted(self, db_session, week):
        result, reviews = week
        raw = RawReview("hash-wed", 1, date(2026, 11, 29), END, "charges are far too high for me")
        again = FakeFetcher([raw])
        one = await build(result, fetcher=again)[0].run(db_session, trigger="manual")
        two = await build(result, fetcher=FakeFetcher([raw]))[0].run(db_session, trigger="manual")
        assert one.info["review_count"] == two.info["review_count"] == len(reviews) + 1

    async def test_the_published_run_replaces_the_preview_and_claims_everything(
        self, db_session, week
    ):
        result, reviews = week
        await build(result)[0].run(db_session, trigger="manual")
        r = await build(result)[0].run(db_session, trigger="scheduled")
        assert r.outcome == "published"
        pulses = list((await db_session.execute(select(Pulse))).scalars())
        assert [(p.pulse_id, p.status) for p in pulses] == [(r.pulse_id, "published")]
        assert await claimed_reviews(db_session) == len(reviews)
        explainers = list((await db_session.execute(select(FeeExplainer))).scalars())
        assert [(e.pulse_id, e.is_canonical) for e in explainers] == [(r.pulse_id, True)]

    async def test_a_blocked_preview_stores_nothing_and_only_warns(self, db_session, week):
        result, _ = week
        report = ValidationReport((Violation("pulse", "too_long"),))
        r = await build(result, validators=SpyValidators(report))[0].run(
            db_session, trigger="manual"
        )
        assert r.outcome == "blocked" and r.violations == ("pulse:too_long",)
        assert await count(db_session, Pulse) == 0 and await claimed_reviews(db_session) == 0
        (alert,) = (await db_session.execute(select(Alert))).scalars()
        assert (alert.code, alert.severity) == ("validation_blocked", "warning")

    async def test_a_failed_preview_warns_and_keeps_the_previous_preview(self, db_session, week):
        result, _ = week
        good = await build(result)[0].run(db_session, trigger="manual")
        bad = await build(result, model=Model("nonsense"))[0].run(db_session, trigger="manual")
        assert bad.outcome == "failed"
        assert [p.pulse_id for p in (await db_session.execute(select(Pulse))).scalars()] == [
            good.pulse_id
        ]
        severities = [a.severity for a in (await db_session.execute(select(Alert))).scalars()]
        assert severities == ["warning"]

    async def test_a_double_trigger_is_stopped_by_the_lock(self, db_session, week):
        result, _ = week
        await start_run(db_session, "weekly_loop", "manual")
        with pytest.raises(PipelineBusy):
            await build(result)[0].run(db_session, trigger="manual")
        assert await count(db_session, Pulse) == 0


class TestTrends:
    """Week-on-week comparison and the baseline marker (2.15, edge-case 2.18)."""

    async def test_the_first_pulse_is_a_baseline(self, db_session, week):
        result, _ = week
        r = await build(result)[0].run(db_session)
        pulse = (await db_session.execute(select(Pulse))).scalar_one()
        assert r.info["trend_status"] == "baseline"
        assert json.loads(pulse.trend_json)["status"] == "baseline"
        assert "Baseline week: no earlier pulse to compare with." in pulse.content
        assert "vs last pulse" not in pulse.content
        assert pulse.status == "published" and pulse.taxonomy_version == 2

    async def test_the_second_week_is_compared_by_share_of_reviews(self, db_session, week):
        result, _ = week  # week 1: fees 6, trading 4, support 2 of 12
        await build(result)[0].run(db_session)
        week2, _ = await second_week(
            db_session, {"fees_charges": 4, "trading_investing": 6, "support_trust": 2}
        )
        r = await build(week2, clock=FrozenClock(NEXT_WEEK))[0].run(db_session)
        assert r.outcome == "published" and r.info["trend_status"] == "compared"

        pulse = (
            await db_session.execute(select(Pulse).where(Pulse.pulse_id == r.pulse_id))
        ).scalar_one()
        from src.weekly_loop.trends import TrendReport

        report = TrendReport.from_json(pulse.trend_json)
        by = report.by_theme()
        assert (by["fees_charges"].direction, by["fees_charges"].delta_points) == ("down", -16.67)
        assert (by["trading_investing"].direction, by["trading_investing"].delta_points) == (
            "up",
            16.67,
        )
        assert by["support_trust"].direction == "flat"
        assert "trading_investing" in report.by_theme() and report.previous_pulse_id
        assert ", up 16.7 pts vs last pulse" in pulse.content
        assert ", down 16.7 pts vs last pulse" in pulse.content
        assert ", flat vs last pulse" in pulse.content
        assert "Baseline" not in pulse.content

    async def test_a_changed_taxonomy_version_is_not_compared(self, db_session, week):
        result, _ = week
        await build(result)[0].run(db_session)
        week2, _ = await second_week(
            db_session, {"fees_charges": 4, "trading_investing": 6, "support_trust": 2}
        )
        r = await build(replace(week2, taxonomy_version=3), clock=FrozenClock(NEXT_WEEK))[0].run(
            db_session
        )
        pulse = (
            await db_session.execute(select(Pulse).where(Pulse.pulse_id == r.pulse_id))
        ).scalar_one()
        assert r.info["trend_status"] == "not_comparable"
        assert "vs last pulse" not in pulse.content
        assert (
            "themes changed from taxonomy v2 to v3" in pulse.content
        )  # the pulse says so (arch §4.4)
        assert pulse.taxonomy_version == 3

    async def test_a_preview_is_compared_with_the_last_real_pulse_and_never_with_a_preview(
        self, db_session, week
    ):
        result, _ = week
        assert (await build(result)[0].run(db_session, trigger="manual")).info[
            "trend_status"
        ] == "baseline"
        again = await build(result)[0].run(db_session, trigger="manual")
        assert again.info["trend_status"] == "baseline"  # the earlier preview is not a reference
        real = await build(result)[0].run(db_session)
        assert real.info["trend_status"] == "baseline"  # and there is still no real pulse before it

    async def test_theme_rows_keep_the_subtopic_of_each_review(self, db_session, week):
        result, _ = week
        await build(result)[0].run(db_session)
        subtopics = {r.subtopic for r in (await db_session.execute(select(ThemeReview))).scalars()}
        assert subtopics and None not in subtopics
