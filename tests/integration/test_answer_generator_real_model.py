"""Facts answers over the real BGE-embedded corpus with a scripted chat model (task 1.8)."""

from __future__ import annotations

import pytest

from src.core.answer_generator import FactsAnswerGenerator
from src.core.llm import LLMResponse
from src.core.rate_limit import LLMBudgetExceeded
from tests.integration.test_retriever_real_model import (  # noqa: F401  (fixture + skip marker)
    pytestmark,
    retriever,
)

LARGE_URL = "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth"


class ScriptedLLM:
    provider_name = "openai"

    def __init__(self, reply) -> None:
        self.reply = reply
        self.calls = 0

    async def generate(self, prompt, system_prompt=None, temperature=0.1, max_tokens=1024):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return LLMResponse(self.reply, "scripted", prompt_tokens=180, completion_tokens=25)


async def test_expense_ratio_answer_cites_the_scheme_page(retriever):  # noqa: F811
    llm = ScriptedLLM("The expense ratio of HDFC Large Cap Fund Direct Growth is 0.99%.")
    a = await FactsAnswerGenerator(retriever, llm).answer(
        "What's the expense ratio of HDFC large cap mutual fund?"
    )
    assert a.status == "answered" and a.source == "llm"
    assert a.citation.source_url == LARGE_URL
    assert a.citation.chunks[0].chunk_id and len(a.citation.chunks[0].content_hash) == 64
    assert a.render().count("http") == 1


async def test_a_wrong_figure_from_the_model_is_replaced_by_the_page_text(retriever):  # noqa: F811
    llm = ScriptedLLM("The expense ratio is 1.50%.")  # not on the page
    a = await FactsAnswerGenerator(retriever, llm).answer(
        "What's the expense ratio of HDFC large cap mutual fund?"
    )
    assert a.source == "extractive" and "0.99%" in a.answer and "1.50" not in a.answer


async def test_when_the_budget_is_spent_the_page_text_is_still_cited(retriever):  # noqa: F811
    llm = ScriptedLLM(LLMBudgetExceeded("tpd", "daily token budget used up"))
    a = await FactsAnswerGenerator(retriever, llm).answer("What is the exit load of HDFC Mid Cap?")
    assert a.status == "answered" and a.source == "extractive"
    assert "Exit load" in a.answer and a.citation.source_url.endswith(
        "hdfc-mid-cap-fund-direct-growth"
    )


async def test_out_of_scope_questions_never_reach_the_model(retriever):  # noqa: F811
    llm = ScriptedLLM("should not be called")
    gen = FactsAnswerGenerator(retriever, llm)
    for q in [
        "What is the NAV of HDFC Large Cap today?",
        "What is the expense ratio of SBI Bluechip Fund?",
        "What is the weather in Mumbai today?",
    ]:
        assert (await gen.answer(q)).status == "not_covered"
    assert (await gen.answer("What's the expense ratio?")).status == "ambiguous_scheme"
    assert llm.calls == 0


@pytest.mark.parametrize(
    "question",
    [
        "What is the lock-in period for ELSS?",
        "How do I generate my CAS from CAMS?",
    ],
)
async def test_single_scheme_and_help_questions_answer(retriever, question):  # noqa: F811
    a = await FactsAnswerGenerator(retriever, ScriptedLLM(LLMBudgetExceeded("rpm", "x"))).answer(
        question
    )
    assert a.status == "answered" and a.citation.source_url.startswith("https://groww.in/")
