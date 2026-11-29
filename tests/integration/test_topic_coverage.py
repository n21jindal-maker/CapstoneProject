"""
Topic coverage (task 1.11): every required topic, for every scheme that has it.

Required topics (plan 1.11): expense ratio, exit load, minimum SIP / lump sum, ELSS lock-in,
riskometer, benchmark, fund manager, download steps. Also covered: tax, overview and the Gold
FoF's underlying fund, so every section the pipeline produces is exercised (12 topics).

For each (scheme, topic) the suite checks, over the real BGE-embedded corpus built from the saved
Groww pages:

  1. retrieval  - the first chunk is that scheme's chunk for that topic;
  2. answer     - the answer states the expected fact, with the page's own wording;
  3. citation   - exactly one link, the scheme's page, on the allowlist, with its last-checked date;
  4. model path - a model that quotes the chunk passes the grounding check unchanged.

The expected facts below are written by hand from the saved pages (tests/fixtures/groww), not
computed by the chunker, so a chunker or retriever regression cannot hide behind itself. Topics a
scheme genuinely lacks (Gold FoF SIP/lump sum, ELSS section 80C) must come back "not covered".
Skipped when the BGE model is not cached.
"""

from __future__ import annotations

# ruff: noqa: F811  (the imported `retriever` fixture is re-named by each test's argument)
from datetime import date

import pytest

from src.core.answer_generator import FactsAnswerGenerator
from src.core.compliance_patterns import split_sentences
from src.core.llm import LLMResponse
from src.core.rate_limit import LLMBudgetExceeded
from src.ingestion.sections import KNOWN_ABSENT_TOPICS
from tests.integration.test_retriever_real_model import (  # noqa: F401  (fixture + skip marker)
    REGISTRY,
    pytestmark,
    retriever,
)

FETCHED = date(2026, 11, 25)

NAMES = {
    "hdfc-large-cap": "HDFC Large Cap Fund",
    "hdfc-mid-cap": "HDFC Mid Cap Fund",
    "hdfc-small-cap": "HDFC Small Cap Fund",
    "hdfc-elss": "HDFC ELSS Tax Saver Fund",
    "hdfc-gold-etf-fof": "HDFC Gold ETF Fund of Fund",
}
EQUITY = ("hdfc-large-cap", "hdfc-mid-cap", "hdfc-small-cap", "hdfc-elss")

QUESTION = {
    "expense_ratio": "What is the expense ratio of {name}?",
    "exit_load": "What is the exit load of {name}?",
    "minimum_sip": "What is the minimum SIP amount for {name}?",
    "minimum_lumpsum": "What is the minimum lumpsum investment in {name}?",
    "riskometer": "What is the riskometer rating of {name}?",
    "benchmark": "What is the benchmark of {name}?",
    "fund_manager": "Who is the fund manager of {name}?",
    "tax": "How is {name} taxed when I redeem it?",
    "overview": "What is the investment objective of {name}?",
}

# (scheme, section) -> a fact the answer must state, from the saved pages.
FACTS: dict[tuple[str, str], str] = {
    ("hdfc-large-cap", "expense_ratio"): "0.99%",
    ("hdfc-mid-cap", "expense_ratio"): "0.73%",
    ("hdfc-small-cap", "expense_ratio"): "0.79%",
    ("hdfc-elss", "expense_ratio"): "1.18%",
    ("hdfc-gold-etf-fof", "expense_ratio"): "0.20%",
    ("hdfc-large-cap", "exit_load"): "1% if redeemed within 1 year",
    ("hdfc-mid-cap", "exit_load"): "1% if redeemed within 1 year",
    ("hdfc-small-cap", "exit_load"): "1% if redeemed within 1 year",
    ("hdfc-elss", "exit_load"): "Nil",
    ("hdfc-gold-etf-fof", "exit_load"): "1%, if redeemed within 15 days",
    ("hdfc-large-cap", "minimum_sip"): "₹100",
    ("hdfc-mid-cap", "minimum_sip"): "₹100",
    ("hdfc-small-cap", "minimum_sip"): "₹100",
    ("hdfc-elss", "minimum_sip"): "₹500",
    ("hdfc-large-cap", "minimum_lumpsum"): "₹100",
    ("hdfc-mid-cap", "minimum_lumpsum"): "₹100",
    ("hdfc-small-cap", "minimum_lumpsum"): "₹100",
    ("hdfc-elss", "minimum_lumpsum"): "₹500",
    ("hdfc-large-cap", "riskometer"): "Very High",
    ("hdfc-mid-cap", "riskometer"): "Very High",
    ("hdfc-small-cap", "riskometer"): "Very High",
    ("hdfc-elss", "riskometer"): "Very High",
    ("hdfc-gold-etf-fof", "riskometer"): "High",
    ("hdfc-large-cap", "benchmark"): "NIFTY 100",
    ("hdfc-mid-cap", "benchmark"): "NIFTY Midcap 150",
    ("hdfc-small-cap", "benchmark"): "BSE 250 SmallCap",
    ("hdfc-elss", "benchmark"): "NIFTY 500",
    ("hdfc-gold-etf-fof", "benchmark"): "Domestic Price of Gold",
    ("hdfc-large-cap", "fund_manager"): "Rahul Baijal",
    ("hdfc-mid-cap", "fund_manager"): "Chirag Setalvad",
    ("hdfc-small-cap", "fund_manager"): "Dhruv Muchhal",
    ("hdfc-elss", "fund_manager"): "Amar Kalkundrikar",
    ("hdfc-gold-etf-fof", "fund_manager"): "Arun Agarwal",
    ("hdfc-large-cap", "tax"): "20%",
    ("hdfc-mid-cap", "tax"): "20%",
    ("hdfc-small-cap", "tax"): "20%",
    ("hdfc-elss", "tax"): "12.5%",
    ("hdfc-gold-etf-fof", "tax"): "12.5%",
    ("hdfc-large-cap", "overview"): "Large-Cap companies",
    ("hdfc-mid-cap", "overview"): "HDFC Mutual Fund",
    ("hdfc-small-cap", "overview"): "HDFC Mutual Fund",
    ("hdfc-elss", "overview"): "ELSS",
    ("hdfc-gold-etf-fof", "overview"): "HDFC Gold Exchange Traded Fund",
}
# Single-scheme topics and the two help articles.
SPECIAL = [
    ("elss_lock_in", "hdfc-elss", "What is the lock-in period of HDFC ELSS Tax Saver?", "3 years"),
    ("elss_lock_in", "hdfc-elss", "How long is my money locked in HDFC ELSS?", "3 years"),
    ("underlying_etf", "hdfc-gold-etf-fof", "Which fund does HDFC Gold ETF Fund of Fund invest in?", "HDFC Gold ETF"),
    ("statement_download", "groww-help-cas", "How do I generate my CAS from CAMS?", "CAMS"),
    ("statement_download", "groww-help-cas", "Where can I download my consolidated account statement?", "CAS"),
    ("statement_download", "groww-help-elss-tax-statement", "How can I download my ELSS tax statement?", "ELSS"),
]  # fmt: skip

# Sections a scheme does not have; the registry records them as topic_missing.
MISSING = [
    ("hdfc-gold-etf-fof", "minimum_sip"),
    ("hdfc-gold-etf-fof", "minimum_lumpsum"),
]

CASES = [
    pytest.param(section, scheme, QUESTION[section].format(name=NAMES[scheme]), fact, id=f"{scheme}-{section}")
    for (scheme, section), fact in FACTS.items()
] + [
    pytest.param(section, scheme, question, fact, id=f"{scheme}-{section}-{i}")
    for i, (section, scheme, question, fact) in enumerate(SPECIAL)
]  # fmt: skip

# The same facts asked in other words (the paraphrases dense search alone got wrong).
PARAPHRASES = [
    ("What is the TER of HDFC Large Cap?", "hdfc-large-cap", "expense_ratio", "0.99%"),
    ("What annual fee does HDFC Mid Cap charge?", "hdfc-mid-cap", "expense_ratio", "0.73%"),
    ("Is there a penalty if I withdraw HDFC Small Cap early?", "hdfc-small-cap", "exit_load", "1%"),
    ("What's the least I can invest monthly in HDFC Large Cap?", "hdfc-large-cap", "minimum_sip", "₹100"),
    ("Who runs the HDFC Large Cap fund?", "hdfc-large-cap", "fund_manager", "Rahul Baijal"),
    ("What is the risk grade of HDFC Small Cap?", "hdfc-small-cap", "riskometer", "Very High"),
    ("Which index is HDFC Gold ETF FoF compared against?", "hdfc-gold-etf-fof", "benchmark", "Gold"),
    ("For how many years is HDFC ELSS locked in?", "hdfc-elss", "elss_lock_in", "3 years"),
]  # fmt: skip


def _page(scheme: str) -> str:
    return REGISTRY.get_scheme(scheme).source_url


class EchoLLM:
    """A well-behaved model: it quotes the fact it was given, within the three-sentence cap."""

    provider_name = "openai"

    async def generate(self, prompt, system_prompt=None, temperature=0.1, max_tokens=1024):
        first = prompt.split("[1] ", 1)[1].split("\n", 1)[0]
        return LLMResponse(" ".join(split_sentences(first)[:3]), "echo", 150, 40)


class BudgetSpentLLM:
    provider_name = "openai"

    async def generate(self, *a, **k):
        raise LLMBudgetExceeded("tpd", "daily token budget used up")


def _check_citation(answer, scheme):
    cite = answer.citation
    assert cite.source_url == _page(scheme), "cites the scheme's own page"
    assert REGISTRY.is_citation_allowed(cite.source_url)
    assert cite.last_checked == FETCHED
    assert all(c.fetched_on == FETCHED and len(c.content_hash) == 64 for c in cite.chunks)
    assert answer.render().count("http") == 1


@pytest.mark.parametrize(("section", "scheme", "question", "fact"), CASES)
async def test_topic_is_retrieved_answered_and_cited(retriever, section, scheme, question, fact):
    result = retriever.retrieve(question)
    assert result.status == "answer", (result.reason, result.topic_scores)
    top = result.hits[0]
    assert (top.metadata["scheme_id"], top.metadata["section_key"]) == (scheme, section)
    assert fact in top.text

    # Degraded path (no model at all): the page's own text must already be a correct answer.
    plain = await FactsAnswerGenerator(retriever, BudgetSpentLLM()).answer(question)
    assert plain.status == "answered" and plain.source == "extractive"
    assert fact in plain.answer
    _check_citation(plain, scheme)

    # Model path: a model that quotes the chunk passes the grounding check unchanged.
    quoted = await FactsAnswerGenerator(retriever, EchoLLM(), cache_size=0).answer(question)
    assert quoted.source == "llm" and quoted.fallback_reason is None
    if len(split_sentences(top.text)) <= 3:
        assert fact in quoted.answer  # a short chunk is quoted whole
    # A chunk longer than the three-sentence cap (overview, help articles) is what a real model
    # summarises, so only grounding and citation are checked on the model path; the fact itself is
    # checked on the extractive path above.
    _check_citation(quoted, scheme)


@pytest.mark.parametrize(("question", "scheme", "section", "fact"), PARAPHRASES)
async def test_paraphrased_questions_reach_the_same_chunk(
    retriever, question, scheme, section, fact
):
    answer = await FactsAnswerGenerator(retriever, BudgetSpentLLM()).answer(question)
    assert answer.status == "answered", answer.reason
    top = answer.retrieval.hits[0]
    assert (top.metadata["scheme_id"], top.metadata["section_key"]) == (scheme, section)
    assert fact in answer.answer
    _check_citation(answer, scheme)


@pytest.mark.parametrize(("scheme", "section"), MISSING)
async def test_topics_a_scheme_lacks_are_not_covered_not_guessed(retriever, scheme, section):
    question = QUESTION[section].format(name=NAMES[scheme])
    answer = await FactsAnswerGenerator(retriever, EchoLLM()).answer(question)
    assert (answer.status, answer.reason) == ("not_covered", "topic_missing")
    assert answer.citation is None and answer.search_terms


async def test_section_80c_is_not_covered(retriever):
    answer = await FactsAnswerGenerator(retriever, EchoLLM()).answer(
        "What is the Section 80C tax deduction limit for HDFC ELSS?"
    )
    assert answer.status == "not_covered" and answer.citation is None


def test_the_matrix_covers_every_topic_the_registry_lists():
    """No registry topic can be added without a test: every (scheme, topic) is a case or listed missing."""
    covered = set(FACTS) | {(s, sec) for sec, s, _, _ in SPECIAL} | set(MISSING)
    wanted = {
        (source.scheme_id, topic)
        for source in REGISTRY.active_sources()
        for topic in source.topics
        if topic not in KNOWN_ABSENT_TOPICS
    }
    assert wanted - covered == set(), "topics with no coverage case"
    assert covered - wanted == set(), "cases for topics the registry no longer lists"


def test_at_least_ten_topics_are_covered():
    topics = {section for (_, section) in FACTS} | {sec for sec, *_ in SPECIAL}
    assert len(topics) >= 10
    assert {
        "expense_ratio", "exit_load", "minimum_sip", "minimum_lumpsum", "elss_lock_in",
        "riskometer", "benchmark", "fund_manager", "statement_download",
    } <= topics  # fmt: skip
