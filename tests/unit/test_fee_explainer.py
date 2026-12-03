"""Fee explainer (task 2.8): corpus facts only, exactly 2 sources, skipped rather than guessed."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from src.core.llm import LLMResponse
from src.core.rate_limit import LLMBudgetExceeded
from src.core.vector_store import Chunk, VectorStore
from src.weekly_loop.clusterer import FeeConfusion
from src.weekly_loop.fee_explainer import (
    NO_FEE_CONFUSION,
    NOT_COVERED,
    FeeExplainerGenerator,
)

L = "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth"
M = "https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth"
S = "https://groww.in/mutual-funds/hdfc-small-cap-fund-direct-growth"
BAD = "https://evil.example.com/page"

EXIT_L = "HDFC Large Cap Fund Direct Growth - Exit load: Exit load of 1% if redeemed within 1 year."
EXIT_M = "HDFC Mid Cap Fund Direct Growth - Exit load: Exit load of 2% if redeemed within 30 days."
TAX_L = (
    "HDFC Large Cap Fund Direct Growth - Tax implication: If you redeem within one year, returns are "
    "taxed at 20%. Stamp duty on investment: 0.005% (from July 1st, 2020)."
)
TAX_M = TAX_L.replace("Large", "Mid")


class FakeLLM:
    provider_name = "openai"

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def generate(self, prompt, system_prompt=None, temperature=0.1, max_tokens=1024):
        self.prompts.append(prompt)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, LLMResponse):
            return reply
        return LLMResponse(reply, "fake", prompt_tokens=150, completion_tokens=60)


def _chunk(cid, url, section, text, fetched=date(2026, 11, 25)) -> Chunk:
    return Chunk(
        chunk_id=cid,
        scheme_id=url.rsplit("/", 1)[1],
        source_url=url,
        document_type="scheme_page",
        fetched_on=fetched,
        content_hash=cid,
        text=text,
        section_key=section,
    )


def _store(*chunks: Chunk) -> VectorStore:
    store = VectorStore.in_memory(f"t_fee_{id(chunks)}")
    store.upsert(list(chunks), [[1.0, 0.0, 0.0]] * len(chunks))
    return store


REGISTRY = SimpleNamespace(is_citation_allowed=lambda url: url.startswith("https://groww.in/"))
EXIT = FeeConfusion("exit_load", 12, ("r1",), True, {"exit_load": 12})

GOOD = (
    "- Exit load for HDFC Large Cap Fund is 1% if redeemed within 1 year. [1]\n"
    "- Exit load for HDFC Mid Cap Fund is 2% if redeemed within 30 days. [2]"
)


def _gen(llm, *chunks, registry=REGISTRY) -> FeeExplainerGenerator:
    async def no_sleep(_s: float) -> None:
        return None

    return FeeExplainerGenerator(llm, store=_store(*chunks), registry=registry, sleep=no_sleep)


EXIT_CHUNKS = (
    _chunk("c1", L, "exit_load", EXIT_L),
    _chunk("c2", M, "exit_load", EXIT_M, fetched=date(2026, 11, 20)),
)


class TestSkips:
    async def test_no_fee_confusion(self):
        out = await _gen(FakeLLM(GOOD), *EXIT_CHUNKS).generate(None)
        assert out.explainer is None and out.skipped_reason == NO_FEE_CONFUSION

    async def test_unexplainable_topic_is_not_covered_without_a_model_call(self):
        llm = FakeLLM(GOOD)
        brokerage = FeeConfusion("brokerage", 25, (), False, {})
        out = await _gen(llm, *EXIT_CHUNKS).generate(brokerage)
        assert out.skipped_reason == NOT_COVERED and not llm.prompts

    async def test_one_source_is_not_enough(self):
        llm = FakeLLM(GOOD)
        out = await _gen(llm, EXIT_CHUNKS[0]).generate(EXIT)
        assert out.skipped_reason == NOT_COVERED and not llm.prompts

    async def test_no_chunks_for_the_topic(self):
        out = await _gen(FakeLLM(GOOD), _chunk("c1", L, "overview", "Overview text")).generate(EXIT)
        assert out.skipped_reason == NOT_COVERED

    async def test_same_page_twice_counts_once(self):
        a = _chunk("c1", L, "exit_load", EXIT_L)
        b = _chunk("c9", L, "exit_load", EXIT_L)
        out = await _gen(FakeLLM(GOOD), a, b).generate(EXIT)
        assert out.skipped_reason == NOT_COVERED

    async def test_page_off_the_allowlist_does_not_count(self):
        bad = _chunk("c2", BAD, "exit_load", EXIT_M)
        out = await _gen(FakeLLM(GOOD), EXIT_CHUNKS[0], bad).generate(EXIT)
        assert out.skipped_reason == NOT_COVERED


class TestExplainer:
    async def test_model_bullets_two_sources_earliest_date(self):
        out = await _gen(FakeLLM(GOOD), *EXIT_CHUNKS).generate(EXIT)
        e = out.explainer
        assert e and e.fallback_reason is None
        assert len(e.bullets) == 2 and "[1]" not in e.bullets[0]
        assert e.sources == (L, M) and len(set(e.sources)) == 2
        assert e.last_checked == date(2026, 11, 20)  # the earlier fetched_on of the two
        assert e.tokens == 210 and e.chunk_ids == ("c1", "c2")
        assert "Last checked: 20 Nov 2026" in e.text and L in e.text

    async def test_only_two_sources_even_with_more_pages(self):
        third = _chunk("c3", S, "exit_load", EXIT_L.replace("Large", "Small"))
        out = await _gen(FakeLLM(GOOD), *EXIT_CHUNKS, third).generate(EXIT)
        assert out.explainer.sources == (L, M)  # sorted by URL, first two

    async def test_only_the_topic_chunks_reach_the_model(self):
        llm = FakeLLM(GOOD)
        other = _chunk("c5", L, "expense_ratio", "HDFC Large Cap Fund - Expense ratio: 0.98%.")
        await _gen(llm, *EXIT_CHUNKS, other).generate(EXIT)
        assert "0.98" not in llm.prompts[0] and "Exit load" in llm.prompts[0]

    async def test_stamp_duty_keeps_only_its_sentence(self):
        llm = FakeLLM(
            "- Stamp duty on investment in HDFC Large Cap Fund is 0.005%. [1]\n"
            "- Stamp duty on investment in HDFC Mid Cap Fund is 0.005%. [2]"
        )
        chunks = (_chunk("t1", L, "tax", TAX_L), _chunk("t2", M, "tax", TAX_M))
        fee = FeeConfusion("stamp_duty", 5, (), True, {})
        out = await _gen(llm, *chunks).generate(fee)
        assert out.explainer.fallback_reason is None
        assert "20%" not in llm.prompts[0] and "0.005%" in llm.prompts[0]

    async def test_six_bullets_is_the_limit(self):
        many = "\n".join(
            f"- Exit load for HDFC Large Cap Fund is 1% in year 1. [{1 + i % 2}]" for i in range(7)
        )
        out = await _gen(FakeLLM(many), *EXIT_CHUNKS).generate(EXIT)
        assert out.explainer.fallback_reason == "ungrounded"  # 7 bullets, twice


class TestWording:
    async def test_tag_removal_leaves_no_space_before_the_full_stop(self):
        reply = GOOD.replace("year. [1]", "year [1].").replace("days. [2]", "days [2].")
        e = (await _gen(FakeLLM(reply), *EXIT_CHUNKS).generate(EXIT)).explainer
        assert all(" ." not in b for b in e.bullets) and e.fallback_reason is None

    async def test_identical_bullets_are_said_once_but_both_sources_stay(self):
        chunks = (_chunk("t1", L, "tax", TAX_L), _chunk("t2", M, "tax", TAX_M))
        same = (
            "- Stamp duty on investment is 0.005%. [1]\n- Stamp duty on investment is 0.005%. [2]"
        )
        fee = FeeConfusion("stamp_duty", 5, (), True, {})
        e = (await _gen(FakeLLM(same), *chunks).generate(fee)).explainer
        assert len(e.bullets) == 1 and e.sources == (L, M)


class TestChecks:
    @pytest.mark.parametrize(
        "bad",
        [
            "- Exit load for HDFC Large Cap Fund is 3% if redeemed within 1 year. [1]\n- Exit load for HDFC Mid Cap Fund is 2% if redeemed within 30 days. [2]",  # figure not in the fact
            "- Exit load for HDFC Large Cap Fund is 1% if redeemed within 1 year. [1]",  # fact 2 unused
            "- Exit load for HDFC Large Cap Fund is 1% if redeemed within 1 year.\n- Exit load for HDFC Mid Cap Fund is 2% if redeemed within 30 days. [2]",  # no tag
            "- You should invest because exit load is 1% in HDFC Large Cap Fund. [1]\n- Exit load for HDFC Mid Cap Fund is 2% if redeemed within 30 days. [2]",  # advice
            "No bullets here, just prose.",
        ],
    )
    async def test_bad_reply_retries_then_falls_back(self, bad):
        llm = FakeLLM(bad)
        e = (await _gen(llm, *EXIT_CHUNKS).generate(EXIT)).explainer
        assert len(llm.prompts) == 2 and "previous reply" in llm.prompts[1]
        assert e.fallback_reason == "ungrounded"
        assert e.bullets == (EXIT_L, EXIT_M)  # the chunks' own sentences
        assert e.sources == (L, M)

    async def test_retry_can_repair_the_reply(self):
        llm = FakeLLM("nonsense", GOOD)
        e = (await _gen(llm, *EXIT_CHUNKS).generate(EXIT)).explainer
        assert e.fallback_reason is None and len(llm.prompts) == 2 and e.tokens == 420

    async def test_links_are_stripped_and_cut_off_reply_is_not_trusted(self):
        linked = GOOD.replace("1 year.", "1 year. https://x.example/y")
        e = (await _gen(FakeLLM(linked), *EXIT_CHUNKS).generate(EXIT)).explainer
        assert all("http" not in b for b in e.bullets)
        cut = LLMResponse(GOOD, "fake", 100, 700, finish_reason="length")
        e = (await _gen(FakeLLM(cut), *EXIT_CHUNKS).generate(EXIT)).explainer
        assert e.fallback_reason == "ungrounded"


class TestFallbacks:
    async def test_mock_provider_is_extractive(self):
        llm = FakeLLM(GOOD)
        llm.provider_name = "mock"
        e = (await _gen(llm, *EXIT_CHUNKS).generate(EXIT)).explainer
        assert (
            e.fallback_reason == "no_llm_provider" and not llm.prompts and e.model == "extractive"
        )

    async def test_daily_budget_falls_back(self):
        llm = FakeLLM(LLMBudgetExceeded("tpd", "daily"))
        e = (await _gen(llm, *EXIT_CHUNKS).generate(EXIT)).explainer
        assert e.fallback_reason == "llm_budget:tpd" and e.bullets == (EXIT_L, EXIT_M)

    async def test_minute_budget_waits_then_succeeds(self):
        slept: list[float] = []

        async def sleep(s: float) -> None:
            slept.append(s)

        llm = FakeLLM(LLMBudgetExceeded("tpm", "minute", retry_after=7), GOOD)
        gen = FeeExplainerGenerator(llm, store=_store(*EXIT_CHUNKS), registry=REGISTRY, sleep=sleep)
        e = (await gen.generate(EXIT)).explainer
        assert slept == [8] and e.fallback_reason is None

    async def test_provider_error_falls_back_with_its_type(self):
        e = (await _gen(FakeLLM(TimeoutError()), *EXIT_CHUNKS).generate(EXIT)).explainer
        assert e.fallback_reason == "model_error:TimeoutError" and len(e.bullets) == 2
