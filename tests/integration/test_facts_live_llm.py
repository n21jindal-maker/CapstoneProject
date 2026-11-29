"""
Real chat model, real BGE retrieval, saved Groww pages (task 1.11). Opt-in: spends API tokens.

    RUN_LIVE_LLM=1 python -m pytest tests/integration/test_facts_live_llm.py -o addopts=""

Needs LLM_PROVIDER=openai and OPENAI_API_KEY (openai/gpt-oss-120b). About 260 tokens a question
against the 200K/day budget; the shared rate limiter applies, so this cannot overspend it.
Checks what mocks cannot: that the real model quotes the right fact, answers in the cap, and
says NOT_COVERED when the chunk lacks the answer.
"""

from __future__ import annotations

# ruff: noqa: F401, F811  (the `retriever` fixture is imported, then named by each test)
import os

import pytest

from src.core.answer_generator import FactsAnswerGenerator
from src.core.compliance_patterns import compliance_scanner, split_sentences
from src.core.config import settings
from src.core.llm import llm_client
from tests.integration.test_retriever_real_model import REGISTRY, retriever
from tests.integration.test_retriever_real_model import pytestmark as _model_marker

pytestmark = [
    _model_marker,
    # One event loop for the module: the shared model client keeps pooled connections that are
    # bound to the loop that opened them.
    pytest.mark.asyncio(loop_scope="module"),
    pytest.mark.skipif(
        os.environ.get("RUN_LIVE_LLM") != "1", reason="set RUN_LIVE_LLM=1 to spend tokens"
    ),
    pytest.mark.skipif(
        settings.llm_provider != "openai" or not settings.openai_api_key,
        reason="needs LLM_PROVIDER=openai and OPENAI_API_KEY",
    ),
]

# (question, scheme page fragment, every token the answer must contain)
LIVE = [
    ("What is the expense ratio of HDFC Large Cap Fund?", "hdfc-large-cap", ["0.99%"]),
    ("What is the exit load of HDFC Mid Cap Fund?", "hdfc-mid-cap", ["1%", "1 year"]),
    ("What is the minimum SIP amount for HDFC ELSS Tax Saver Fund?", "hdfc-elss", ["500"]),
    ("What is the lock-in period of HDFC ELSS?", "hdfc-elss", ["3 years"]),
    ("What is the riskometer rating of HDFC Gold ETF Fund of Fund?", "hdfc-gold-etf-fof", ["High"]),
    ("What is the benchmark of HDFC Small Cap Fund?", "hdfc-small-cap", ["BSE 250 SmallCap"]),
    ("Who is the fund manager of HDFC Large Cap Fund?", "hdfc-large-cap", ["Rahul Baijal"]),
    ("What annual fee does HDFC Mid Cap charge?", "hdfc-mid-cap", ["0.73%"]),
    ("What's the least I can invest monthly in HDFC Large Cap?", "hdfc-large-cap", ["100"]),
]  # fmt: skip


@pytest.fixture(scope="module")
def generator(retriever):
    return FactsAnswerGenerator(retriever, llm_client, cache_size=0)


@pytest.mark.parametrize(("question", "page", "tokens"), LIVE)
async def test_real_model_answers_with_the_right_fact(generator, question, page, tokens):
    a = await generator.answer(question)
    assert a.status == "answered", a.reason
    assert a.source == "llm", f"model path expected, got {a.source} ({a.fallback_reason})"
    for token in tokens:
        assert token.lower() in a.answer.lower(), a.answer
    assert a.citation.source_url == REGISTRY.get_scheme(page).source_url
    assert a.render().count("http") == 1
    assert len(split_sentences(a.answer)) <= 3
    assert compliance_scanner.scan_advice(a.answer, "outbound") == []  # no advice language
    assert a.tokens_used < 1000  # the budget math in the plan holds


async def test_real_model_says_not_covered_when_the_chunk_lacks_the_answer(generator):
    """Routed to a real chunk, but the attribute asked for is not in it."""
    a = await generator.answer(
        "What is the fund house's head office address, per the HDFC Large Cap overview?"
    )
    # Either the router places it nowhere, or the model says NOT_COVERED. Never an invented address.
    assert a.status == "not_covered" or "address" not in a.answer.lower()


async def test_real_model_answers_the_covered_half_of_a_mixed_question(generator):
    """NAV is never ingested; the exit load is. The exit load must still be answered."""
    a = await generator.answer("What is the NAV and exit load of HDFC Mid Cap Fund?")
    assert a.status == "answered" and a.source == "llm", (a.status, a.reason)
    assert "1%" in a.answer and "1 year" in a.answer
    assert a.answer.endswith("(Not covered by the available sources: NAV.)")


async def test_real_model_gives_a_full_sentence_not_a_bare_word(generator):
    a = await generator.answer("What is the riskometer rating of HDFC Gold ETF Fund of Fund?")
    assert a.status == "answered" and "High" in a.answer
    assert len(a.answer.split()) >= 4, a.answer  # not just "High."
