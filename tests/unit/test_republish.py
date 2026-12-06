"""Republish (task 2.18): only the Google steps, idempotent, and never a blind second append."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from src.core.clock import FrozenClock
from src.core.config import settings
from src.core.db import Alert, FeeExplainer, PipelineRun, Pulse, PulseWindow
from src.core.runs import PipelineBusy, start_run
from src.mcp_integrations.workspace_mcp import (
    TOOL_DOCS_APPEND,
    TOOL_GMAIL_DRAFT,
    McpTransportError,
)
from src.weekly_loop.docs_publisher import DocsPublisher
from src.weekly_loop.gmail_publisher import GmailPublisher
from src.weekly_loop.publishing import window_label
from src.weekly_loop.republish import (
    DocsUncertain,
    NotRepublishable,
    PulseNotFound,
    Republisher,
    explainer_text,
)
from tests.unit.test_publishers import FakeClient, appended, drafted, failed, no_sleep
from tests.unit.test_validators import _explainer

NOW = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
START = datetime(2026, 11, 23, 18, 30, tzinfo=UTC)
END = datetime(2026, 11, 30, 18, 30, tzinfo=UTC)
CONTENT = "Weekly Pulse: 24 Nov 2026 to 1 Dec 2026 (IST), 12 new reviews\n\nTop themes\n1. Fees: 6 reviews"


async def stored(
    session,
    *,
    pulse_id="p-1",
    status="partially_published",
    doc_url=None,
    draft_id=None,
    docs_status="failed",
    gmail_status="failed",
    with_window=True,
    with_explainer=True,
) -> Pulse:
    window_id = None
    if with_window:
        session.add(
            PulseWindow(
                pulse_window_id=f"w-{pulse_id}", window_start=START, window_end=END, is_manual=False
            )
        )
        window_id = f"w-{pulse_id}"
        await session.flush()
    session.add(
        Pulse(
            pulse_id=pulse_id,
            pulse_window_id=window_id,
            status=status,
            content=CONTENT,
            word_count=20,
            doc_url=doc_url,
            gmail_draft_id=draft_id,
            docs_status=docs_status,
            gmail_status=gmail_status,
        )
    )
    await session.flush()
    if with_explainer:
        e = _explainer()
        session.add(
            FeeExplainer(
                pulse_id=pulse_id,
                fee_topic=e.fee_topic,
                content="\n".join(f"- {b}" for b in e.bullets),
                bullet_count=len(e.bullets),
                source_link_1=e.sources[0],
                source_link_2=e.sources[1],
                last_checked=e.last_checked,
                is_canonical=True,
            )
        )
    await session.commit()
    return await session.get(Pulse, pulse_id)


def republisher(docs_client, gmail_client, *, docs_id="doc1", to="team@example.com") -> Republisher:
    return Republisher(
        DocsPublisher(docs_client, document_id=docs_id, sleep=no_sleep),
        GmailPublisher(gmail_client, recipients=to, subject="Weekly Pulse", sleep=no_sleep),
        FrozenClock(NOW),
    )


async def runs(session) -> list[PipelineRun]:
    return list((await session.execute(select(PipelineRun))).scalars())


class TestRepublish:
    async def test_both_steps_run_when_neither_landed(self, db_session):
        await stored(db_session)
        docs, gmail = FakeClient(appended()), FakeClient(drafted("d-9"))
        r = await republisher(docs, gmail).republish(db_session, "p-1", actor="alice")

        assert (
            r.complete
            and r.status == "published"
            and (r.docs_status, r.gmail_status) == ("published", "created")
        )
        pulse = await db_session.get(Pulse, "p-1")
        assert pulse.status == "published" and pulse.published_at is not None
        assert (
            pulse.doc_url == "https://docs.google.com/document/d/doc1/edit"
            and pulse.gmail_draft_id == "d-9"
        )
        assert (pulse.docs_status, pulse.gmail_status) == ("published", "created")
        ((dname, dargs),) = docs.calls
        ((gname, gargs),) = gmail.calls
        assert (dname, gname) == (TOOL_DOCS_APPEND, TOOL_GMAIL_DRAFT)
        label = window_label(START, END)
        assert f"Pulse p-1 · {label}" in dargs["content"] and CONTENT in dargs["content"]
        assert "Fee explainer: Exit load" in dargs["content"] and "Fee explainer" in gargs["body"]

    async def test_the_stored_content_is_what_is_sent(self, db_session):
        await stored(db_session)
        e = _explainer()
        row = (await db_session.execute(select(FeeExplainer))).scalar_one()
        assert explainer_text(row) == e.text  # rebuilt exactly as the weekly run published it

    async def test_only_gmail_runs_when_the_doc_already_has_the_pulse(self, db_session):
        await stored(
            db_session,
            doc_url="https://docs.google.com/document/d/doc1/edit",
            docs_status="published",
        )
        docs, gmail = FakeClient(appended()), FakeClient(drafted("d-9"))
        r = await republisher(docs, gmail).republish(db_session, "p-1")
        assert docs.calls == [] and len(gmail.calls) == 1
        assert r.complete and r.docs_status == "skipped" and r.gmail_status == "created"

    async def test_only_docs_runs_when_the_draft_already_exists(self, db_session):
        await stored(db_session, draft_id="d-old", gmail_status="created")
        docs, gmail = FakeClient(appended()), FakeClient(drafted("d-new"))
        r = await republisher(docs, gmail).republish(db_session, "p-1")
        assert gmail.calls == [] and len(docs.calls) == 1 and r.complete
        assert (await db_session.get(Pulse, "p-1")).gmail_draft_id == "d-old"  # never replaced

    async def test_nothing_is_called_when_both_steps_are_already_done(self, db_session):
        await stored(
            db_session,
            doc_url="https://docs.google.com/document/d/doc1/edit",
            draft_id="d-old",
            docs_status="published",
            gmail_status="created",
            status="validated",
        )
        docs, gmail = FakeClient(appended()), FakeClient(drafted())
        r = await republisher(docs, gmail).republish(db_session, "p-1")
        assert docs.calls == [] and gmail.calls == [] and r.complete

    async def test_a_validated_pulse_that_never_reached_google_can_be_republished(self, db_session):
        await stored(db_session, status="validated", docs_status=None, gmail_status=None)
        r = await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
            db_session, "p-1"
        )
        assert r.complete and (await db_session.get(Pulse, "p-1")).status == "published"

    async def test_a_pulse_without_an_explainer_republishes_without_one(self, db_session):
        await stored(db_session, with_explainer=False)
        docs = FakeClient(appended())
        await republisher(docs, FakeClient(drafted())).republish(db_session, "p-1")
        assert "Fee explainer" not in docs.calls[0][1]["content"]

    async def test_it_leaves_a_clean_run_record_that_the_schedule_gate_ignores(self, db_session):
        await stored(db_session)
        r = await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
            db_session, "p-1", actor="alice"
        )
        (run,) = await runs(db_session)
        assert (run.pipeline, run.trigger, run.status, run.actor, run.run_id) == (
            "republish",
            "manual",
            "succeeded",
            "alice",
            r.run_id,
        )
        from src.weekly_loop.schedule_gate import decide

        d = await decide(db_session, NOW, event="schedule", cron="30 3 * * 1")
        assert d.action == "run"  # a republish is not a weekly run: it must not mark the week done


class TestFailures:
    async def test_a_step_that_fails_again_keeps_the_pulse_partial_and_alerts(self, db_session):
        await stored(db_session)
        docs = FakeClient(failed(TOOL_DOCS_APPEND, "AUTHENTICATION_REQUIRED"))
        r = await republisher(docs, FakeClient(drafted("d-9"))).republish(db_session, "p-1")
        assert not r.complete and r.status == "partially_published" and r.docs_status == "failed"
        pulse = await db_session.get(Pulse, "p-1")
        assert (
            pulse.status == "partially_published"
            and pulse.doc_url is None
            and pulse.gmail_draft_id == "d-9"
        )
        assert pulse.published_at is None
        (run,) = await runs(db_session)
        assert run.status == "partially_published"
        (alert,) = (await db_session.execute(select(Alert))).scalars()
        assert (alert.code, alert.severity) == ("republish_incomplete", "error")

    async def test_not_configured_is_reported_not_raised(self, db_session, monkeypatch):
        monkeypatch.setattr(settings, "google_docs_document_id", "")
        await stored(db_session)
        r = await republisher(
            FakeClient(appended()), FakeClient(drafted()), docs_id="", to="x"
        ).republish(db_session, "p-1")
        assert (r.docs_status, r.gmail_status) == (
            "not_configured",
            "not_configured",
        ) and not r.complete

    async def test_an_unexpected_error_releases_the_lock(self, db_session):
        await stored(db_session)

        class Boom:
            async def publish(self, *a, **k):
                raise RuntimeError("boom")

        pub = Republisher(
            Boom(),
            GmailPublisher(FakeClient(drafted()), recipients="a@b.co", sleep=no_sleep),
            FrozenClock(NOW),
        )
        with pytest.raises(RuntimeError):
            await pub.republish(db_session, "p-1")
        assert (await runs(db_session))[0].status == "failed"
        again = await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
            db_session, "p-1"
        )
        assert again.complete  # the lock was released

    async def test_a_second_republish_is_refused_while_one_runs(self, db_session):
        await stored(db_session)
        await start_run(db_session, "republish", "manual", clock=FrozenClock(NOW))
        docs = FakeClient(appended())
        with pytest.raises(PipelineBusy):
            await republisher(docs, FakeClient(drafted())).republish(db_session, "p-1")
        assert docs.calls == []

    async def test_a_weekly_run_does_not_block_a_republish(self, db_session):
        await stored(db_session)
        await start_run(db_session, "weekly_loop", "scheduled", clock=FrozenClock(NOW))
        r = await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
            db_session, "p-1"
        )
        assert r.complete


class TestRefusals:
    async def test_no_such_pulse(self, db_session):
        with pytest.raises(PulseNotFound):
            await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
                db_session, "nope"
            )

    @pytest.mark.parametrize("status", ["published", "preview"])
    async def test_complete_and_preview_pulses_are_refused(self, db_session, status):
        await stored(db_session, status=status, with_window=status != "preview")
        docs = FakeClient(appended())
        with pytest.raises(NotRepublishable) as exc:
            await republisher(docs, FakeClient(drafted())).republish(db_session, "p-1")
        assert exc.value.status == status and docs.calls == [] and await runs(db_session) == []

    async def test_a_pulse_without_a_window_is_never_published(self, db_session):
        await stored(
            db_session, with_window=False
        )  # partially_published but no window: not a real pulse
        with pytest.raises(NotRepublishable):
            await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
                db_session, "p-1"
            )

    async def test_running_it_twice_never_publishes_twice(self, db_session):
        await stored(db_session)
        docs, gmail = FakeClient(appended()), FakeClient(drafted())
        pub = republisher(docs, gmail)
        await pub.republish(db_session, "p-1")
        with pytest.raises(NotRepublishable):  # now published
            await pub.republish(db_session, "p-1")
        assert len(docs.calls) == 1 and len(gmail.calls) == 1


class TestUncertainDocs:
    """The server cannot read a Doc: a possibly-landed append is never retried on the system's say-so."""

    async def test_an_uncertain_append_needs_the_operators_confirmation(self, db_session):
        await stored(db_session, docs_status="uncertain")
        docs, gmail = FakeClient(appended()), FakeClient(drafted())
        with pytest.raises(DocsUncertain):
            await republisher(docs, gmail).republish(db_session, "p-1")
        assert docs.calls == [] and gmail.calls == [] and await runs(db_session) == []

    async def test_with_the_confirmation_it_appends(self, db_session):
        await stored(db_session, docs_status="uncertain")
        docs = FakeClient(appended())
        r = await republisher(docs, FakeClient(drafted())).republish(
            db_session, "p-1", docs_confirmed_absent=True
        )
        assert r.complete and len(docs.calls) == 1

    @pytest.mark.parametrize("earlier", ["failed", "not_configured", None])
    async def test_other_earlier_outcomes_are_safe_to_retry(self, db_session, earlier):
        await stored(db_session, docs_status=earlier)
        docs = FakeClient(appended())
        r = await republisher(docs, FakeClient(drafted())).republish(db_session, "p-1")
        assert r.complete and len(docs.calls) == 1

    async def test_a_doc_link_on_record_wins_over_an_uncertain_status(self, db_session):
        await stored(
            db_session,
            doc_url="https://docs.google.com/document/d/doc1/edit",
            docs_status="uncertain",
        )
        docs = FakeClient(appended())
        r = await republisher(docs, FakeClient(drafted())).republish(db_session, "p-1")
        assert docs.calls == [] and r.docs_status == "skipped"

    async def test_a_republish_that_is_itself_uncertain_is_recorded_and_blocks_the_next(
        self, db_session
    ):
        await stored(db_session)
        docs = FakeClient(McpTransportError("timeout", maybe_applied=True))
        r = await republisher(docs, FakeClient(drafted())).republish(db_session, "p-1")
        assert r.docs_status == "uncertain" and not r.complete
        assert (await db_session.get(Pulse, "p-1")).docs_status == "uncertain"
        with pytest.raises(DocsUncertain):
            await republisher(FakeClient(appended()), FakeClient(drafted())).republish(
                db_session, "p-1"
            )
        assert len(docs.calls) == 1  # never blindly retried

    async def test_gmail_is_not_held_back_by_an_uncertain_doc(self, db_session):
        await stored(db_session, docs_status="uncertain")
        gmail = FakeClient(drafted("d-1"))
        with pytest.raises(DocsUncertain):
            await republisher(FakeClient(appended()), gmail).republish(db_session, "p-1")
        assert (
            gmail.calls == []
        )  # the whole call is refused until the operator has looked at the Doc


def test_dates_in_the_stored_explainer_row_match(db_session=None):
    row = FeeExplainer(
        fee_topic="exit_load",
        content="- a\n- b",
        bullet_count=2,
        source_link_1="https://groww.in/x",
        source_link_2=None,
        last_checked=date(2026, 11, 5),
    )
    assert explainer_text(row).endswith("Sources: https://groww.in/x\nLast checked: 5 Nov 2026")
