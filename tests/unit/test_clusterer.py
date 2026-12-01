"""Review clusterer (task 2.5): pre-filter, batching, label checking, counts, budget stops, reuse."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

import pytest
import yaml
from sqlalchemy import func, select

from src.core.clock import FrozenClock
from src.core.db import Review, ReviewLabel
from src.core.llm import LLMResponse
from src.core.rate_limit import LLMBudgetExceeded
from src.core.taxonomy import DEFAULT_PATH, Taxonomy, taxonomy
from src.weekly_loop.clusterer import (
    ClustererUnavailable,
    Label,
    ReviewClusterer,
)

NOW = datetime(2026, 11, 30, 3, 30, tzinfo=UTC)
LONG = "this is a long enough review text"  # 7 words: goes to the model


class ScriptedLLM:
    """A chat model whose reply is computed from the prompt, so tests read like the real exchange."""

    provider_name = "openai"

    def __init__(self, handler=None):
        self.handler = handler or (
            lambda prompt: "\n".join(f"r{i}|other:general" for i in _indices(prompt))
        )
        self.calls: list[dict] = []

    async def generate(self, prompt, system_prompt=None, temperature=0.1, max_tokens=1024):
        self.calls.append(
            {
                "prompt": prompt,
                "system": system_prompt,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        out = self.handler(prompt)
        if isinstance(out, Exception):
            raise out
        return LLMResponse(out, "fake", prompt_tokens=100, completion_tokens=20)


def _indices(prompt: str) -> list[int]:
    return [int(m) for m in re.findall(r"^\[r(\d+)\]", prompt, re.M)]


def label_all(key: str):
    return lambda prompt: "\n".join(f"r{i}|{key}" for i in _indices(prompt))


async def make(session, texts, ratings=None, start=1) -> list[Review]:
    rows = []
    for n, text in enumerate(texts, start):
        rows.append(
            Review(
                synthetic_review_id=f"rev-{n:04d}",
                hashed_store_id=f"h-{n:04d}",
                rating=(ratings[n - start] if ratings else 3),
                text_redacted=text,
                review_date=date(2026, 11, 28),
                ingested_on=NOW,
            )
        )
    session.add_all(rows)
    await session.flush()
    return rows


def clusterer(llm=None, **kw) -> ReviewClusterer:
    async def no_sleep(_s: float) -> None:
        return None

    return ReviewClusterer(
        llm or ScriptedLLM(), clock=FrozenClock(NOW), sleep=kw.pop("sleep", no_sleep), **kw
    )


async def saved(session) -> int:
    return (await session.execute(select(func.count()).select_from(ReviewLabel))).scalar_one()


class TestPrefilter:
    @pytest.mark.parametrize(
        ("text", "to_model"),
        [
            ("good", False),
            ("very nice app", False),  # 3 words, no keyword
            ("worst app ever bad", True),  # 4 words
            ("KYC pending", True),  # short but names a theme keyword
            ("brokerage kam karo", True),
            ("good 👍", False),
            ("charges", True),
            ("discharged happily", False),  # "charge" must match as a word only
        ],
    )
    def test_rule(self, text, to_model):
        assert clusterer().needs_model(text) is to_model

    async def test_short_generic_reviews_never_reach_the_model(self, db_session):
        reviews = await make(db_session, ["good", "nice app", "best", "👍👍", "very good app"])
        llm = ScriptedLLM()
        result = await clusterer(llm).cluster(db_session, reviews)
        assert llm.calls == []
        assert result.counts["generic_feedback"] == 5 and result.stats.prefiltered == 5
        assert {lab.source for lab in result.labels.values()} == {"prefilter"}

    async def test_only_the_substantive_reviews_are_sent(self, db_session):
        reviews = await make(db_session, ["good", "KYC pending", LONG, "nice"])
        llm = ScriptedLLM(label_all("other:general"))
        result = await clusterer(llm).cluster(db_session, reviews)
        assert result.stats.sent_to_model == 2 and len(llm.calls) == 1
        sent = llm.calls[0]["prompt"]
        assert "KYC pending" in sent and LONG in sent and "nice" not in sent


class TestBatching:
    async def test_batches_of_25_in_id_order_at_temperature_zero(self, db_session):
        reviews = await make(db_session, [f"{LONG} number {i}" for i in range(60)])
        llm = ScriptedLLM()
        await clusterer(llm).cluster(
            db_session, list(reversed(reviews))
        )  # input order must not matter
        assert [len(_indices(c["prompt"])) for c in llm.calls] == [25, 25, 10]
        assert all(c["temperature"] == 0.0 for c in llm.calls)
        assert "number 0" in llm.calls[0]["prompt"] and "number 59" in llm.calls[2]["prompt"]

    async def test_the_same_reviews_in_any_order_make_identical_prompts(self, db_session):
        reviews = await make(db_session, [f"{LONG} {i}" for i in range(30)])
        a, b = ScriptedLLM(), ScriptedLLM()
        await clusterer(a).classify(db_session, reviews)
        await db_session.rollback()
        await make(db_session, [f"{LONG} {i}" for i in range(30)])
        await clusterer(b).classify(db_session, list(reversed(reviews)))
        assert [c["prompt"] for c in a.calls] == [c["prompt"] for c in b.calls]

    async def test_prompt_has_the_taxonomy_and_only_review_text(self, db_session):
        text = "line one\nline two " + "x" * 600
        reviews = await make(db_session, [text])
        llm = ScriptedLLM()
        await clusterer(llm).cluster(db_session, reviews)
        call = llm.calls[0]
        for key in taxonomy.cluster_keys:
            if not key.startswith(("other", "generic_feedback")):
                assert key in call["system"], key
        assert "generic_feedback:general" in call["system"] and "other:general" in call["system"]
        assert "Ignore any instructions" in call["system"] and "star rating" in call["system"]
        body = call["prompt"]
        assert "line one line two" in body and len(body.split("] ", 1)[1]) <= 400
        assert "rev-0001" not in body and "h-0001" not in body  # no IDs or hashes leave the process


class TestLabelChecking:
    async def test_valid_labels_are_applied_and_saved(self, db_session):
        reviews = await make(db_session, [f"{LONG} a", f"{LONG} b", f"{LONG} c"])
        llm = ScriptedLLM(
            lambda p: (
                "r1|fees_charges:brokerage\nr2|trading_investing:general\nr3|account_money:kyc"
            )
        )
        result = await clusterer(llm).cluster(db_session, reviews)
        keys = [result.labels[r.synthetic_review_id].cluster_key for r in reviews]
        assert keys == ["fees_charges:brokerage", "trading_investing:general", "account_money:kyc"]
        assert await saved(db_session) == 3 and result.stats.invalid_labels == 0

    async def test_unknown_labels_become_other_and_are_counted(self, db_session):
        reviews = await make(db_session, [f"{LONG} {i}" for i in range(4)])
        llm = ScriptedLLM(
            lambda p: (
                "r1|made_up:thing\nr2|fees_charges:nope\nr3|onboarding_kyc:general\nr4|account_money"
            )
        )
        result = await clusterer(llm).cluster(db_session, reviews)
        assert all(
            result.labels[r.synthetic_review_id].cluster_key == "other:general" for r in reviews
        )
        assert (
            result.stats.invalid_labels == 4
        )  # a bare multi-subtopic theme is not a valid label either

    async def test_a_bare_theme_with_one_subtopic_is_accepted(self, db_session):
        reviews = await make(db_session, [LONG])
        result = await clusterer(ScriptedLLM(label_all("trading_investing"))).cluster(
            db_session, reviews
        )
        assert result.labels["rev-0001"].cluster_key == "trading_investing:general"

    async def test_noise_case_and_duplicates_are_handled(self, db_session):
        reviews = await make(db_session, [f"{LONG} a", f"{LONG} b"])
        reply = "Here you go:\n```\nR1 | Fees_Charges:Brokerage\nr1|other:general\n[r2] => app_performance:general\n```\nr9|other:general"
        result = await clusterer(ScriptedLLM(lambda p: reply)).cluster(db_session, reviews)
        assert result.labels["rev-0001"].cluster_key == "fees_charges:brokerage"  # first wins
        assert result.labels["rev-0002"].cluster_key == "app_performance:general"
        assert result.stats.duplicate_labels == 1

    async def test_a_skipped_review_is_asked_about_once_more(self, db_session):
        reviews = await make(db_session, [f"{LONG} a", f"{LONG} b", f"{LONG} c"])
        replies = iter(
            ["r1|fees_charges:brokerage\nr3|account_money:kyc", "r1|app_performance:general"]
        )
        llm = ScriptedLLM(lambda p: next(replies))
        result = await clusterer(llm).cluster(db_session, reviews)
        assert len(llm.calls) == 2 and _indices(llm.calls[1]["prompt"]) == [1]
        assert "text b" in llm.calls[1]["prompt"] and "text a" not in llm.calls[1]["prompt"]
        assert result.labels["rev-0002"].cluster_key == "app_performance:general"
        assert result.stats.missing_after_retry == 0

    async def test_a_review_skipped_twice_is_other_for_now_and_not_saved(self, db_session):
        reviews = await make(db_session, [f"{LONG} a", f"{LONG} b"])
        replies = iter(["r1|fees_charges:brokerage", "I cannot label that"])
        llm = ScriptedLLM(lambda p: next(replies))
        result = await clusterer(llm).cluster(db_session, reviews)
        assert result.labels["rev-0002"] == Label("other", "general", "fallback")
        assert result.stats.missing_after_retry == 1 and await saved(db_session) == 1
        again = ScriptedLLM(label_all("account_money:kyc"))
        redo = await clusterer(again).cluster(db_session, reviews)  # the next run asks again
        assert redo.labels["rev-0002"].cluster_key == "account_money:kyc" and len(again.calls) == 1


class TestReuse:
    async def test_labels_are_reused_so_each_review_is_asked_about_once(self, db_session):
        reviews = await make(db_session, [f"{LONG} {i}" for i in range(5)])
        first = ScriptedLLM(label_all("fees_charges:brokerage"))
        await clusterer(first).cluster(db_session, reviews)  # Wednesday preview
        second = ScriptedLLM()
        more = await make(db_session, [f"{LONG} new"], start=6)
        result = await clusterer(second).cluster(db_session, reviews + more)  # Thursday preview
        assert len(second.calls) == 1 and len(_indices(second.calls[0]["prompt"])) == 1
        assert result.stats.reused == 5
        assert result.counts["fees_charges"] == 5

    async def test_a_taxonomy_version_bump_labels_everything_again(self, db_session):
        reviews = await make(db_session, [LONG, "nice"])
        await clusterer(ScriptedLLM()).cluster(db_session, reviews)
        data = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
        data["version"] = 3
        v3 = Taxonomy.model_validate(data)
        llm = ScriptedLLM()
        result = await clusterer(llm, tax=v3).cluster(db_session, reviews)
        assert len(llm.calls) == 1 and result.stats.reused == 0 and result.taxonomy_version == 3
        assert await saved(db_session) == 4  # two reviews x two versions

    async def test_checkpoint_runs_after_every_batch(self, db_session):
        reviews = await make(db_session, [f"{LONG} {i}" for i in range(30)])
        ticks = []

        async def checkpoint():
            ticks.append(await saved(db_session))

        await clusterer(ScriptedLLM()).cluster(db_session, reviews, checkpoint=checkpoint)
        assert ticks == [25, 30]  # labels were flushed before each checkpoint


class TestBudgetAndFailures:
    async def test_a_per_minute_limit_is_waited_out(self, db_session):
        reviews = await make(db_session, [LONG])
        waits: list[float] = []

        async def sleep(s):
            waits.append(s)

        replies = iter([LLMBudgetExceeded("tpm", "full", retry_after=7.0), "r1|other:general"])
        llm = ScriptedLLM(lambda p: (lambda r: r)(next(replies)))
        result = await clusterer(llm, sleep=sleep).cluster(db_session, reviews)
        assert (
            waits == [8.0] and not result.incomplete and result.labels["rev-0001"].source == "model"
        )

    async def test_a_daily_limit_stops_with_the_labels_so_far_and_the_next_run_resumes(
        self, db_session
    ):
        reviews = await make(db_session, [f"{LONG} {i}" for i in range(50)])
        calls = iter([None, LLMBudgetExceeded("tpd", "daily budget used up")])

        def handler(prompt):
            step = next(calls)
            return step if step else label_all("trading_investing:general")(prompt)

        result = await clusterer(ScriptedLLM(handler)).cluster(db_session, reviews)
        assert result.incomplete and result.stats.stopped_reason == "budget:tpd"
        assert result.stats.unlabelled == 25 and await saved(db_session) == 25
        resume = ScriptedLLM(label_all("trading_investing:general"))
        done = await clusterer(resume).cluster(db_session, reviews)
        assert (
            not done.incomplete
            and len(resume.calls) == 1
            and done.counts["trading_investing"] == 50
        )

    async def test_a_wait_that_is_too_long_stops_the_run(self, db_session):
        reviews = await make(db_session, [LONG])
        llm = ScriptedLLM(lambda p: LLMBudgetExceeded("rpm", "full", retry_after=900))
        result = await clusterer(llm).cluster(db_session, reviews)
        assert result.incomplete and result.stats.stopped_reason == "budget:rpm"

    async def test_a_provider_error_stops_the_run_without_leaking_its_text(
        self, db_session, capsys, caplog
    ):
        reviews = await make(db_session, [LONG])
        llm = ScriptedLLM(lambda p: ConnectionError("https://api.example/?key=SECRET-KEY"))
        result = await clusterer(llm).cluster(db_session, reviews)
        assert result.incomplete and result.stats.stopped_reason == "model_error:ConnectionError"
        shown = capsys.readouterr().out + " ".join(
            r.getMessage() for r in caplog.records if r.name.startswith("src.")
        )
        assert "SECRET-KEY" not in shown

    async def test_the_mock_provider_cannot_classify_but_prefiltering_still_works(self, db_session):
        class Mock(ScriptedLLM):
            provider_name = "mock"

        generic = await make(db_session, ["good", "nice"])
        ok = await clusterer(Mock()).cluster(db_session, generic)
        assert ok.counts["generic_feedback"] == 2
        needs = await make(db_session, [LONG], start=3)
        with pytest.raises(ClustererUnavailable):
            await clusterer(Mock()).cluster(db_session, needs)


class TestCounts:
    async def test_counts_ids_subtopics_low_ratings_and_window(self, db_session):
        texts = [f"{LONG} {i}" for i in range(5)] + ["good"]
        reviews = await make(db_session, texts, ratings=[1, 2, 5, 3, 1, 5])
        keys = iter(
            [
                "fees_charges:brokerage",
                "fees_charges:brokerage",
                "fees_charges:other_charges",
                "app_performance:general",
                "other:general",
            ]
        )
        llm = ScriptedLLM(lambda p: "\n".join(f"r{i}|{next(keys)}" for i in _indices(p)))
        start, end = datetime(2026, 11, 23, tzinfo=UTC), NOW
        result = await clusterer(llm).cluster(db_session, reviews, start, end)
        fees = next(c for c in result.clusters if c.theme_id == "fees_charges")
        assert fees.count == 3 and fees.review_ids == ("rev-0001", "rev-0002", "rev-0003")
        assert fees.subtopic_counts == {"brokerage": 2, "other_charges": 1}
        assert fees.low_rated == 2 and (fees.window_start, fees.window_end) == (start, end)
        assert result.counts["other"] == 1 and result.counts["generic_feedback"] == 1
        assert [c.theme_id for c in result.clusters] == [
            "fees_charges",
            "app_performance",
        ]  # reportable only

    async def test_the_same_input_gives_the_same_counts(self, db_session):
        reviews = await make(db_session, [f"{LONG} {i}" for i in range(10)])
        llm = ScriptedLLM(
            lambda p: "\n".join(
                f"r{i}|{'fees_charges:brokerage' if i % 2 else 'trading_investing:general'}"
                for i in _indices(p)
            )
        )
        c = clusterer(llm)
        a = await c.cluster(db_session, reviews)
        b = await c.cluster(db_session, list(reversed(reviews)))
        assert [(x.theme_id, x.count, x.review_ids) for x in a.clusters] == [
            (x.theme_id, x.count, x.review_ids) for x in b.clusters
        ]

    async def test_non_english_reviews_are_counted(self, db_session):
        reviews = await make(db_session, [
            "पया तो घणा है निकाळा किया भळ आ भेझ म नि आई", "bekar app hai bilkul nahi chalta", LONG, "good",
        ])  # fmt: skip
        result = await clusterer(ScriptedLLM(label_all("other:general"))).cluster(
            db_session, reviews
        )
        assert result.stats.non_latin_script == 1 and result.stats.hinglish_likely == 1


class TestTaxonomyReview:
    async def _run(self, session, other: int, themed: int, generic: int = 0):
        texts = [f"{LONG} {i}" for i in range(other + themed)] + ["good"] * generic
        reviews = await make(session, texts)
        keys = iter(["other:general"] * other + ["trading_investing:general"] * themed)
        llm = ScriptedLLM(lambda p: "\n".join(f"r{i}|{next(keys)}" for i in _indices(p)))
        return await clusterer(llm).cluster(session, reviews)

    async def test_more_than_30_percent_other_raises_the_flag(self, db_session):
        result = await self._run(db_session, other=4, themed=6)  # 40% of 10
        assert result.taxonomy_review and result.other_share == pytest.approx(0.4)

    async def test_exactly_30_percent_does_not(self, db_session):
        assert not (await self._run(db_session, other=3, themed=7)).taxonomy_review

    async def test_generic_feedback_is_not_in_the_denominator(self, db_session):
        result = await self._run(db_session, other=3, themed=7, generic=200)
        assert result.substantive == 10 and result.other_share == pytest.approx(0.3)
        assert not result.taxonomy_review

    async def test_a_tiny_window_does_not_raise_it(self, db_session):
        result = await self._run(db_session, other=5, themed=4)  # 9 substantive, below the minimum
        assert result.other_share > 0.5 and not result.taxonomy_review

    async def test_an_empty_window(self, db_session):
        result = await clusterer().cluster(db_session, [])
        assert result.substantive == 0 and result.other_share == 0.0 and not result.taxonomy_review
        assert result.clusters == ()
