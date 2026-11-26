"""Facts answer generator (task 1.8): one citation, never model knowledge, inside the rate limits."""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from src.core import answer_generator as ag
from src.core import llm as llm_module
from src.core.answer_generator import FactsAnswerGenerator, FactsUnavailable
from src.core.embedder import FakeEmbedder
from src.core.llm import LLMResponse
from src.core.rate_limit import (
    Limits,
    LLMBudgetExceeded,
    LLMRateLimiter,
    estimate_tokens,
    set_limiter,
)
from src.core.retriever import Retriever
from src.core.vector_store import VectorStore
from src.ingestion.embedding import embed_and_store
from tests.unit.test_rate_limit import FakeTime
from tests.unit.test_retriever import DESCRIPTORS, REGISTRY, _corpus

L, M, E = "hdfc-large-cap", "hdfc-mid-cap", "hdfc-elss"


class FakeLLM:
    """Scripted chat model. ``replies`` are consumed in order; an Exception is raised."""

    provider_name = "openai"

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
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
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, LLMResponse):
            return reply
        return LLMResponse(reply, "fake", prompt_tokens=200, completion_tokens=30)


@pytest.fixture
async def embedder() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
async def store(embedder) -> VectorStore:
    store = VectorStore.in_memory("t_answer_generator")
    await embed_and_store(_corpus(), embedder, store)
    return store


@pytest.fixture
def retriever(store, embedder, tmp_path) -> Retriever:
    path = tmp_path / "descriptors.yaml"
    path.write_text(DESCRIPTORS, encoding="utf-8")
    return Retriever(
        store,
        embedder,
        REGISTRY,
        descriptors_path=path,
        topic_threshold=0.2,
        topic_margin=0.02,
        score_floor=0.0,
    )


def make(retriever, *replies, **kw) -> tuple[FactsAnswerGenerator, FakeLLM]:
    fake = FakeLLM(*replies)
    return FactsAnswerGenerator(retriever, fake, **kw), fake


EXIT_Q = "what is the exit load charge of hdfc mid cap"
MID_TEXT = "hdfc-mid-cap exit load charge penalty redeem 1 percent"


class TestAnswered:
    async def test_answer_with_exactly_one_citation_and_snapshot(self, retriever):
        gen, fake = make(retriever, "The exit load is 1 percent if redeemed early.")
        a = await gen.answer(EXIT_Q)
        assert a.status == "answered" and a.source == "llm" and a.fallback_reason is None
        assert a.answer == "The exit load is 1 percent if redeemed early."
        assert a.citation.source_url == "https://groww.in/hdfc-mid-cap"
        assert a.citation.last_checked == date(2026, 11, 25)
        snap = a.citation.snapshot()
        assert snap["chunks"] == [
            {
                "chunk_id": "hdfc-mid-cap-exit_load",
                "fetched_on": "2026-11-25",
                "content_hash": "h-hdfc-mid-cap-exit_load",
            }
        ]
        assert a.tokens_used == 230 and a.prompt_version == ag.PROMPT_VERSION

    async def test_render_shows_one_source_with_its_last_checked_date(self, retriever):
        gen, _ = make(retriever, "The exit load is 1 percent.")
        text = (await gen.answer(EXIT_Q)).render()
        assert text.count("http") == 1
        assert text.endswith("Source: https://groww.in/hdfc-mid-cap (last checked 25 Nov 2026)")

    async def test_model_only_sees_the_retrieved_chunk_and_is_told_not_to_guess(self, retriever):
        gen, fake = make(retriever, "The exit load is 1 percent.")
        await gen.answer(EXIT_Q)
        call = fake.calls[0]
        assert f"[1] {MID_TEXT}" in call["prompt"] and "QUESTION: " in call["prompt"]
        assert ag.NOT_COVERED_TOKEN in call["system"] and "ONLY" in call["system"]
        assert call["temperature"] == 0.0
        assert call["max_tokens"] == ag.settings.facts_max_completion_tokens
        assert "hdfc-large-cap" not in call["prompt"]  # other schemes' chunks are not sent

    async def test_links_and_source_lines_in_the_model_text_are_removed(self, retriever):
        gen, _ = make(
            retriever,
            "**The exit load is 1 percent.** See https://example.com/x for more.\nSource: https://example.com",
        )
        a = await gen.answer(EXIT_Q)
        assert "http" not in a.answer and "*" not in a.answer and "Source" not in a.answer
        assert a.answer == "The exit load is 1 percent. See for more."

    async def test_answer_is_cut_to_three_sentences(self, retriever):
        gen, _ = make(retriever, "One. Two. Three. Four. Five.")
        assert (await gen.answer(EXIT_Q)).answer == "One. Two. Three."

    async def test_context_is_limited_to_one_page_and_three_chunks(self, retriever):
        gen, fake = make(retriever, "It is 100.")
        a = await gen.answer("minimum sip monthly amount lumpsum one time of hdfc large cap")
        assert a.status == "answered"
        assert len({c.chunk_id.split("-", 3)[:3].__str__() for c in a.citation.chunks}) == 1
        assert len(a.citation.chunks) <= ag.MAX_CONTEXT_CHUNKS
        assert a.citation.source_url == "https://groww.in/hdfc-large-cap"

    async def test_unsupported_part_of_a_mixed_question_is_called_out(self, retriever):
        gen, _ = make(retriever, "The exit load is 1 percent.")
        a = await gen.answer("nav and exit load charge of hdfc mid cap")
        assert a.answer.endswith("(Not covered by the available sources: NAV.)")
        assert a.unsupported_terms == ("nav",)


class TestNeverModelKnowledge:
    async def test_model_saying_not_covered_becomes_not_covered(self, retriever):
        gen, _ = make(retriever, "NOT_COVERED")
        a = await gen.answer(EXIT_Q)
        assert (a.status, a.reason) == ("not_covered", ag.NOT_IN_CHUNK)
        assert a.citation is None and a.search_terms
        with pytest.raises(ValueError):
            a.render()

    async def test_a_figure_not_in_the_chunk_replaces_the_answer_with_the_chunk(self, retriever):
        gen, _ = make(retriever, "The exit load is 2.5 percent.")  # 2.5 is not in the facts
        a = await gen.answer(EXIT_Q)
        assert a.source == "extractive" and a.fallback_reason == ag.FALLBACK_UNGROUNDED
        assert a.answer == MID_TEXT

    async def test_numbers_are_compared_without_thousands_separators(self, retriever):
        gen, _ = make(retriever, "The exit load is 1 percent.")
        assert (await gen.answer(EXIT_Q)).source == "llm"

    async def test_retrieval_misses_are_never_sent_to_the_model(self, retriever):
        gen, fake = make(retriever, "should not be asked")
        for q, reason in [
            ("exit load of the SBI Bluechip fund", "unknown_scheme"),
            ("what is the nav of hdfc mid cap", "unsupported_attribute"),
            ("tell me about the weather in mumbai", "topic_unplaced"),
            ("minimum sip monthly amount for hdfc gold fund", "topic_missing"),
        ]:
            a = await gen.answer(q)
            assert (a.status, a.reason) == ("not_covered", reason) and a.search_terms
        assert fake.calls == []  # no tokens spent

    async def test_ambiguous_scheme_is_passed_through_without_a_model_call(self, retriever):
        gen, fake = make(retriever, "x")
        a = await gen.answer("what is the exit load charge")
        assert a.status == "ambiguous_scheme" and len(a.candidate_scheme_ids) == 5
        assert fake.calls == []

    async def test_question_pii_is_redacted_before_it_leaves_the_process(self, retriever):
        gen, fake = make(retriever, "The exit load is 1 percent.")
        await gen.answer("my email is jane.doe@example.com, " + EXIT_Q)
        assert "jane.doe@example.com" not in fake.calls[0]["prompt"]


class TestRateLimitDegradation:
    @pytest.mark.parametrize(
        "kind", ["rpm", "tpm", "rpd", "tpd", "server_429", "request_too_large"]
    )
    async def test_a_blocked_call_degrades_to_the_chunk_text_with_the_same_citation(
        self, retriever, kind
    ):
        gen, _ = make(retriever, LLMBudgetExceeded(kind, "blocked", retry_after=30))
        a = await gen.answer(EXIT_Q)
        assert a.status == "answered" and a.source == "extractive"
        assert a.fallback_reason == f"{ag.FALLBACK_BUDGET}:{kind}"
        assert a.answer == MID_TEXT and a.tokens_used == 0
        assert a.citation.source_url == "https://groww.in/hdfc-mid-cap"  # still cited

    async def test_degraded_answers_are_not_cached_so_the_model_returns_when_budget_does(
        self, retriever
    ):
        gen, fake = make(
            retriever,
            LLMBudgetExceeded("tpm", "x"),
            "The exit load is 1 percent.",
        )
        first = await gen.answer(EXIT_Q)
        second = await gen.answer(EXIT_Q)
        assert (first.source, second.source) == ("extractive", "llm") and len(fake.calls) == 2

    async def test_repeat_questions_cost_no_tokens(self, retriever):
        gen, fake = make(retriever, "The exit load is 1 percent.")
        first = await gen.answer(EXIT_Q)
        again = await gen.answer("  What is the EXIT load charge of HDFC Mid Cap ")
        assert (first.source, again.source) == ("llm", "cache") and len(fake.calls) == 1
        assert again.tokens_used == 0 and again.answer == first.answer

    async def test_cache_is_keyed_on_the_chunk_content(self, retriever, store, embedder):
        gen, fake = make(retriever, "The exit load is 1 percent.")
        await gen.answer(EXIT_Q)
        from dataclasses import replace

        mid = next(c for c in _corpus() if c.chunk_id == "hdfc-mid-cap-exit_load")
        await embed_and_store(
            [replace(mid, content_hash="new-hash")], embedder, store
        )  # re-ingested
        await gen.answer(EXIT_Q)
        assert len(fake.calls) == 2

    async def test_cache_can_be_disabled(self, retriever):
        gen, fake = make(retriever, "The exit load is 1 percent.", cache_size=0)
        await gen.answer(EXIT_Q)
        await gen.answer(EXIT_Q)
        assert len(fake.calls) == 2

    async def test_cache_is_bounded(self, retriever):
        gen, fake = make(retriever, "The exit load is 1 percent.", cache_size=1)
        await gen.answer(EXIT_Q)
        await gen.answer("what is the exit load charge of hdfc small cap")
        await gen.answer(EXIT_Q)  # evicted by the second question
        assert len(fake.calls) == 3

    async def test_a_typical_prompt_leaves_room_for_several_calls_a_minute(self):
        """Capacity check against the 8K tokens/minute limit (90% headroom = 7,200)."""
        facts = "\n".join(f"[{i}] " + "x" * 300 for i in range(1, 4))
        worst_case = estimate_tokens(ag.SYSTEM_PROMPT, f"FACTS:\n{facts}\n\nQUESTION: {'q' * 100}")
        worst_case += ag.settings.facts_max_completion_tokens
        assert worst_case < 1200
        assert 7200 // worst_case >= 5  # at least 5 Facts answers per minute, worst case

    async def test_end_to_end_with_the_real_limiter_and_an_exhausted_day(
        self, retriever, tmp_path, monkeypatch
    ):
        ft = FakeTime()
        limiter = LLMRateLimiter(
            Limits(rpm=30, tpm=8000, rpd=1000, tpd=900, headroom=1.0, max_wait_seconds=10),
            usage_file=tmp_path / "usage.json",
            clock=ft.wall,
            monotonic=ft.monotonic,
            sleep=ft.sleep,
        )
        set_limiter(limiter)
        try:
            monkeypatch.setattr(ag.settings, "openai_api_key", "k")
            calls = []

            async def create(**kw):
                calls.append(kw)
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="The exit load is 1 percent."),
                            finish_reason="stop",
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=250, completion_tokens=40),
                )

            monkeypatch.setattr(
                llm_module,
                "AsyncOpenAI",
                lambda **kw: SimpleNamespace(
                    chat=SimpleNamespace(completions=SimpleNamespace(create=create))
                ),
            )
            client = llm_module.LLMClient.__new__(llm_module.LLMClient)
            client._provider = llm_module._OpenAIProvider()
            gen = FactsAnswerGenerator(retriever, client, cache_size=0)

            first = await gen.answer(EXIT_Q)
            assert first.source == "llm" and limiter.usage_today["tokens"] == 290  # settled
            # 900-token day, 290 used, a call reserves about 400 + prompt: the third no longer fits
            second = await gen.answer(EXIT_Q)
            third = await gen.answer(EXIT_Q)
            sources = [first.source, second.source, third.source]
            assert sources[0] == "llm" and "extractive" in sources
            degraded = next(a for a in (second, third) if a.source == "extractive")
            assert degraded.fallback_reason == f"{ag.FALLBACK_BUDGET}:tpd"
            assert degraded.answer == MID_TEXT and degraded.citation is not None
            assert len(calls) < 3  # the exhausted budget stopped real calls
        finally:
            set_limiter(None)


class TestOtherFailures:
    async def test_model_errors_make_facts_unavailable(self, retriever):
        gen, _ = make(retriever, RuntimeError("boom"))
        with pytest.raises(FactsUnavailable):
            await gen.answer(EXIT_Q)

    async def test_timeout_makes_facts_unavailable(self, retriever):
        class Slow(FakeLLM):
            async def generate(self, *a, **k):
                await asyncio.sleep(1)

        gen = FactsAnswerGenerator(retriever, Slow(), timeout_seconds=0.05)
        with pytest.raises(FactsUnavailable, match="in time"):
            await gen.answer(EXIT_Q)

    async def test_mock_provider_never_trusted(self, retriever):
        fake = FakeLLM("[MOCK_RESPONSE:ab12] placeholder")
        fake.provider_name = "mock"
        a = await FactsAnswerGenerator(retriever, fake).answer(EXIT_Q)
        assert a.source == "extractive" and a.fallback_reason == ag.FALLBACK_NO_PROVIDER
        assert a.answer == MID_TEXT and fake.calls == []

    @pytest.mark.parametrize(
        ("response", "tokens"),
        [
            (LLMResponse("", "fake", 100, 400, finish_reason="length"), 500),  # reasoning ate it
            (LLMResponse("partial answ", "fake", 100, 400, finish_reason="length"), 500),
            (LLMResponse("   ", "fake", 100, 5, finish_reason="stop"), 105),
        ],
    )
    async def test_empty_or_cut_off_completion_degrades(self, retriever, response, tokens):
        gen, _ = make(retriever, response)
        a = await gen.answer(EXIT_Q)
        assert a.source == "extractive" and a.fallback_reason == ag.FALLBACK_EMPTY
        assert a.answer == MID_TEXT and a.tokens_used == tokens  # the spent tokens are reported

    @pytest.mark.parametrize(
        "reply", ["NOT_COVERED", "**NOT_COVERED**", "  not_covered.", '"NOT_COVERED"']
    )
    async def test_not_covered_is_recognised_however_the_model_formats_it(self, retriever, reply):
        gen, _ = make(retriever, reply)
        assert (await gen.answer(EXIT_Q)).reason == ag.NOT_IN_CHUNK
