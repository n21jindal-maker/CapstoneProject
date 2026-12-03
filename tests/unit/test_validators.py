"""Validators (task 2.9): every check blocks publish on its own, from a fully valid baseline."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from src.core.vector_store import Chunk, VectorStore
from src.weekly_loop.fee_explainer import FeeExplainer
from src.weekly_loop.pulse_generator import (
    ActionIdea,
    PulseDraft,
    Quote,
    SupportSignal,
    ThemeLine,
)
from src.weekly_loop.validators import Validators

START = datetime(2026, 11, 24, 3, 30, tzinfo=UTC)
END = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
L = "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth"
M = "https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth"

REVIEWS = {
    "rev-a": "they charge too much compared to other apps and the fees are confusing",
    "rev-b": "my money was stuck and support never replied to my ticket for many days",
    "rev-c": "please add futures and options in the basket it is still not available here",
    "rev-d": "another fee review that is not quoted anywhere in the pulse text itself",
}
REVIEW_ROWS = [SimpleNamespace(synthetic_review_id=k, text_redacted=v) for k, v in REVIEWS.items()]

THEMES = (
    ThemeLine(1, "fees_charges", "Fees & charges", 2, 1, ("rev-a", "rev-d")),
    ThemeLine(2, "support_trust", "Support & trust", 1, 1, ("rev-b",)),
    ThemeLine(3, "trading_investing", "Trading & investing features", 1, 0, ("rev-c",)),
)
QUOTES = (
    Quote("fees_charges", "rev-a", REVIEWS["rev-a"], 1),
    Quote("support_trust", "rev-b", REVIEWS["rev-b"], 1),
    Quote("trading_investing", "rev-c", REVIEWS["rev-c"], 2),
)
ACTIONS = (
    ActionIdea("fees_charges", "Fees & charges: Show a clear fee breakdown before each order."),
    ActionIdea("support_trust", "Support & trust: Reply to stuck-money tickets within a day."),
    ActionIdea("trading_investing", "Trading & investing features: Add futures to the basket."),
)


def _text(themes=THEMES, quotes=QUOTES, actions=ACTIONS) -> str:
    lines = ["Weekly Pulse: 24 Nov 2026 to 1 Dec 2026 (IST), 4 new reviews", "", "Top themes"]
    lines += [
        f"{t.rank}. {t.label}: {t.count} reviews ({t.low_rated} rated 1-2 stars)" for t in themes
    ]
    lines += ["", "What users said"]
    label = {t.theme_id: t.label for t in themes}
    lines += [f"“{q.text}” ({label.get(q.theme_id, '?')}, {q.synthetic_review_id})" for q in quotes]
    lines += ["", "Action ideas"] + [f"- {a.text}" for a in actions]
    return "\n".join(lines)


def _draft(**kw) -> PulseDraft:
    base = dict(
        text=_text(),
        word_count=0,
        themes=THEMES,
        quotes=QUOTES,
        actions=ACTIONS,
        support_signals=(),
        taxonomy_note=None,
        window_start=START,
        window_end=END,
        review_count=4,
        first_review_date=date(2026, 11, 24),
        last_review_date=date(2026, 11, 30),
        taxonomy_version=2,
        prompt_version="pulse.v1",
        model="fake",
        tokens=0,
    )
    base.update(kw)
    return PulseDraft(**base)


def _chunk(cid, url, text, fetched) -> Chunk:
    return Chunk(cid, url.rsplit("/", 1)[1], url, "scheme_page", fetched, cid, text, "exit_load")


def _store() -> VectorStore:
    store = VectorStore.in_memory("t_validators")
    chunks = [
        _chunk(
            "c1",
            L,
            "HDFC Large Cap - Exit load: Exit load of 1% if redeemed within 1 year.",
            date(2026, 11, 25),
        ),
        _chunk(
            "c2",
            M,
            "HDFC Mid Cap - Exit load: Exit load of 2% if redeemed within 30 days.",
            date(2026, 11, 20),
        ),
    ]
    store.upsert(chunks, [[1.0, 0.0, 0.0]] * len(chunks))
    return store


REGISTRY = SimpleNamespace(
    is_citation_allowed=lambda url: url.startswith("https://groww.in/"),
    reload_if_changed=lambda: False,
)


def _explainer(**kw) -> FeeExplainer:
    base = dict(
        fee_topic="exit_load",
        title="Exit load",
        bullets=(
            "HDFC Large Cap has an exit load of 1% if redeemed within 1 year.",
            "HDFC Mid Cap has an exit load of 2% if redeemed within 30 days.",
        ),
        sources=(L, M),
        last_checked=date(2026, 11, 20),
        chunk_ids=("c1", "c2"),
        model="fake",
        tokens=0,
        prompt_version="fee_explainer.v1",
    )
    base.update(kw)
    return FeeExplainer(**base)


@pytest.fixture(scope="module")
def v() -> Validators:
    return Validators(store=_store(), registry=REGISTRY)


def codes(violations) -> list[str]:
    return [x.code for x in violations]


class TestValidBaseline:
    def test_valid_pulse_and_explainer_pass(self, v):
        report = v.validate(_draft(), REVIEW_ROWS, _explainer())
        assert report.ok and not report.blocked and report.codes == ()

    def test_explainer_is_optional(self, v):
        assert v.validate(_draft(), REVIEW_ROWS, None).ok

    def test_fewer_themes_and_quotes_are_fine_when_declared(self, v):
        themes, quotes = THEMES[:2], QUOTES[:1]
        actions = ACTIONS[:2] + (
            ActionIdea("fees_charges", "Fees & charges: Publish a fee guide."),
        )
        draft = _draft(
            text=_text(themes, quotes, actions),
            themes=themes,
            quotes=quotes,
            actions=actions,
            themes_without_quote=("support_trust",),
        )
        assert v.validate_pulse(draft, REVIEW_ROWS) == []


class TestPulse:
    def test_over_250_words(self, v):
        long = _text() + "\n" + " ".join(["word"] * 250)
        assert "too_long" in codes(v.validate_pulse(_draft(text=long), REVIEW_ROWS))

    def test_word_count_is_recomputed_not_trusted(self, v):
        long = _text() + "\n" + " ".join(["word"] * 250)
        assert "too_long" in codes(v.validate_pulse(_draft(text=long, word_count=10), REVIEW_ROWS))

    @pytest.mark.parametrize(
        ("kw", "code"),
        [
            ({"themes": ()}, "theme_count"),
            ({"themes": THEMES + (replace(THEMES[0], rank=4, theme_id="x"),)}, "theme_count"),
            (
                {"themes": (replace(THEMES[0], review_ids=()),) + THEMES[1:]},
                "theme_without_review_ids",
            ),
            (
                {"themes": (replace(THEMES[0], review_ids=("rev-a", "ghost")),) + THEMES[1:]},
                "theme_review_not_in_window",
            ),
            ({"themes": (replace(THEMES[0], count=9),) + THEMES[1:]}, "theme_count_mismatch"),
            ({"themes": (replace(THEMES[0], label=""),) + THEMES[1:]}, "theme_incomplete"),
            (
                {"themes": (replace(THEMES[0], theme_id="generic_feedback"),) + THEMES[1:]},
                "theme_not_reportable",
            ),
        ],
    )
    def test_theme_rules(self, v, kw, code):
        assert code in codes(v.validate_pulse(_draft(**kw), REVIEW_ROWS))

    def test_theme_missing_from_text(self, v):
        text = _text().replace("Fees & charges: 2 reviews", "Fees: 2 reviews")
        assert "theme_not_in_text" in codes(v.validate_pulse(_draft(text=text), REVIEW_ROWS))

    def test_window_missing_or_reversed(self, v):
        assert "window_missing" in codes(v.validate_pulse(_draft(window_end=START), REVIEW_ROWS))

    def test_window_dates_must_be_in_the_text(self, v):
        text = _text().replace("1 Dec 2026", "2 Dec 2026")
        assert "window_not_in_text" in codes(v.validate_pulse(_draft(text=text), REVIEW_ROWS))


class TestQuotes:
    def test_not_verbatim(self, v):
        bad = (replace(QUOTES[0], text=REVIEWS["rev-a"].replace("charge", "bill")),) + QUOTES[1:]
        out = codes(v.validate_pulse(_draft(quotes=bad, text=_text(quotes=bad)), REVIEW_ROWS))
        assert "quote_not_verbatim" in out

    def test_partial_quote_is_allowed_but_must_be_in_the_text(self, v):
        part = (replace(QUOTES[0], text="they charge too much compared to other apps"),) + QUOTES[
            1:
        ]
        assert v.validate_pulse(_draft(quotes=part, text=_text(quotes=part)), REVIEW_ROWS) == []
        assert "quote_not_in_text" in codes(v.validate_pulse(_draft(quotes=part), REVIEW_ROWS))

    def test_review_outside_the_window(self, v):
        bad = (replace(QUOTES[0], synthetic_review_id="ghost"),) + QUOTES[1:]
        out = codes(v.validate_pulse(_draft(quotes=bad, text=_text(quotes=bad)), REVIEW_ROWS))
        assert "quote_review_not_in_window" in out and "quote_review_not_in_theme" in out

    def test_quote_from_another_themes_review(self, v):
        bad = (replace(QUOTES[0], synthetic_review_id="rev-b", text=REVIEWS["rev-b"]),) + QUOTES[1:]
        out = codes(v.validate_pulse(_draft(quotes=bad, text=_text(quotes=bad)), REVIEW_ROWS))
        assert "quote_review_not_in_theme" in out

    def test_quote_for_unreported_theme(self, v):
        bad = (replace(QUOTES[0], theme_id="other"),) + QUOTES[1:]
        out = codes(v.validate_pulse(_draft(quotes=bad, text=_text(quotes=bad)), REVIEW_ROWS))
        assert "quote_theme_not_reported" in out

    def test_missing_quote_without_a_reason(self, v):
        out = codes(
            v.validate_pulse(_draft(quotes=QUOTES[:2], text=_text(quotes=QUOTES[:2])), REVIEW_ROWS)
        )
        assert "quote_missing" in out

    def test_two_quotes_for_one_theme(self, v):
        dup = QUOTES + (replace(QUOTES[0], synthetic_review_id="rev-d", text=REVIEWS["rev-d"]),)
        out = codes(v.validate_pulse(_draft(quotes=dup, text=_text(quotes=dup)), REVIEW_ROWS))
        assert "quote_duplicate_theme" in out


class TestActions:
    def test_wrong_count(self, v):
        two = ACTIONS[:2]
        assert "action_count" in codes(
            v.validate_pulse(_draft(actions=two, text=_text(actions=two)), REVIEW_ROWS)
        )

    def test_idea_must_name_a_reported_theme(self, v):
        bad = (
            ActionIdea("fees_charges", "Show a clear fee breakdown before each order."),
        ) + ACTIONS[1:]
        out = codes(v.validate_pulse(_draft(actions=bad, text=_text(actions=bad)), REVIEW_ROWS))
        assert "action_theme_not_named" in out

    def test_idea_for_unreported_theme(self, v):
        bad = (ActionIdea("other", "Other: do something."),) + ACTIONS[1:]
        out = codes(v.validate_pulse(_draft(actions=bad, text=_text(actions=bad)), REVIEW_ROWS))
        assert "action_theme_not_reported" in out


class TestSupportSignals:
    def test_valid_signal(self, v):
        s = SupportSignal("fees_charges:exit_load", 4, START, END)
        assert v.validate_pulse(_draft(support_signals=(s,)), REVIEW_ROWS) == []

    @pytest.mark.parametrize(
        ("signal", "code"),
        [
            (SupportSignal("", 4, START, END), "signal_cluster_key"),
            (SupportSignal("made:up", 4, START, END), "signal_cluster_key"),
            (SupportSignal("fees_charges:exit_load", 0, START, END), "signal_count"),
            (SupportSignal("fees_charges:exit_load", 4, END, START), "signal_window"),
        ],
    )
    def test_invalid_signal(self, v, signal, code):
        assert code in codes(v.validate_pulse(_draft(support_signals=(signal,)), REVIEW_ROWS))


class TestTextScans:
    @pytest.mark.parametrize(
        ("addition", "code"),
        [
            ("Contact me at someone@example.com", "pii_found"),
            ("Call 9876543210 now", "pii_found"),
            ("This fund gave 25% returns last year", "returns_figure"),
            ("Growth was 18% in a year", "returns_figure"),  # bare % outside a fee sentence
            ("You should buy this fund", "advice_language"),
        ],
    )
    def test_pulse_scans(self, v, addition, code):
        assert code in codes(v.validate_pulse(_draft(text=_text() + "\n" + addition), REVIEW_ROWS))

    def test_violation_details_never_hold_text(self, v):
        out = v.validate_pulse(_draft(text=_text() + "\nCall 9876543210 now"), REVIEW_ROWS)
        assert all("9876543210" not in str(x) for x in out)


class TestExplainer:
    @pytest.mark.parametrize(
        ("kw", "code"),
        [
            ({"bullets": ()}, "bullet_count"),
            (
                {"bullets": tuple(["Exit load of 1% if redeemed within 1 year."] * 7)},
                "bullet_count",
            ),
            ({"bullets": ("Exit load of 1% if redeemed within 1 year.", "  ")}, "bullet_empty"),
            ({"fee_topic": "brokerage_plus"}, "fee_topic_unknown"),
            ({"sources": (L,)}, "source_count"),
            ({"sources": (L, L)}, "source_count"),
            ({"sources": (L, "https://evil.example.com/x")}, "source_not_allowlisted"),
            ({"sources": (L, "https://groww.in/other-page")}, "source_not_in_corpus"),
            ({"chunk_ids": ("c1", "nope")}, "chunk_not_in_corpus"),
            ({"chunk_ids": ("c1", "c1")}, "source_not_cited_by_chunk"),
            ({"last_checked": date(2026, 11, 25)}, "last_checked_wrong"),
            (
                {
                    "bullets": (
                        "Exit load is 9% if redeemed within 1 year.",
                        "Exit load of 2% within 30 days.",
                    )
                },
                "bullet_figure_not_in_chunks",
            ),
        ],
    )
    def test_each_rule(self, v, kw, code):
        assert code in codes(v.validate_explainer(_explainer(**kw)))

    def test_percent_outside_a_fee_sentence_is_flagged(self, v):
        bad = _explainer(bullets=("It rose 1% within 1 year.", "Exit load of 2% within 30 days."))
        assert "returns_figure" in codes(v.validate_explainer(bad))

    def test_pii_and_advice(self, v):
        bad = _explainer(
            bullets=(
                "Mail me at someone@example.com about the exit load of 1%.",
                "You should buy; exit load 2%.",
            )
        )
        out = codes(v.validate_explainer(bad))
        assert "pii_found" in out and "advice_language" in out

    def test_a_failing_explainer_blocks_a_valid_pulse(self, v):
        report = v.validate(_draft(), REVIEW_ROWS, _explainer(sources=(L,)))
        assert report.blocked and "explainer:source_count" in report.codes
        assert all(x.output == "explainer" for x in report.violations)


def test_extractive_fallback_bullets_pass(v):
    """The chunks' own sentences (the 2.8 fallback) must be publishable too."""
    chunks = v._store.collection.get(ids=["c1", "c2"], include=["documents"])
    bullets = tuple(chunks["documents"])
    assert v.validate_explainer(_explainer(bullets=bullets)) == []
