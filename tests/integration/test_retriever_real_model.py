"""
Retriever against the real BGE model (task 1.7). Skipped when the model is not cached.

Builds the 47 chunks from the saved Groww pages, embeds them with the real model and checks
the strategy's headline behaviour: paraphrases route to the right section, unknown schemes and
unsupported attributes are "not covered", scheme-less questions are ambiguous.
Thresholds are the shipped defaults, so this also guards against a model or descriptor change
silently moving the router.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.core.config import settings
from src.core.embedder import FastEmbedEmbedder
from src.core.registry import SourceRegistry
from src.core.retriever import Retriever
from src.core.vector_store import VectorStore
from src.ingestion.chunker import ChunkedSource, chunk_source
from src.ingestion.embedding import embed_and_store
from src.ingestion.fetcher import FetchedPage

FIXTURES = Path("tests/fixtures/groww")
REGISTRY = SourceRegistry(path=Path("config/source_registry.yaml"))
FIXTURE_FOR = {
    "hdfc-large-cap": "hdfc-large-cap",
    "hdfc-mid-cap": "hdfc-mid-cap",
    "hdfc-small-cap": "hdfc-small-cap",
    "hdfc-elss": "hdfc-elss",
    "hdfc-gold-etf-fof": "hdfc-gold-etf-fof",
    "groww-help-elss-tax-statement": "help-elss-tax-statement",
    "groww-help-cas": "help-cas",
}


def _model_cached() -> bool:
    root = Path(settings.embedding_cache_dir) / "models--Qdrant--bge-base-en-v1.5-onnx-Q"
    return (root / "snapshots" / settings.embedding_model_revision).exists()


pytestmark = pytest.mark.skipif(not _model_cached(), reason="BGE model not cached")


@pytest.fixture(scope="module")
def retriever() -> Retriever:
    chunks = []
    for source in REGISTRY.active_sources():
        data = json.loads((FIXTURES / f"{FIXTURE_FOR[source.scheme_id]}.json").read_text("utf-8"))
        html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'
        page = FetchedPage(
            source.scheme_id, source.source_url, source.source_url, 200, "text/html", html,
            datetime(2026, 11, 25, tzinfo=UTC),
        )  # fmt: skip
        result = chunk_source(source, page)
        assert isinstance(result, ChunkedSource)
        chunks.extend(result.chunks)
    assert len(chunks) == 47

    import asyncio

    embedder = FastEmbedEmbedder(local_files_only=True)
    store = VectorStore.in_memory("t_retriever_real")
    asyncio.run(embed_and_store(chunks, embedder, store))
    return Retriever(store, embedder, REGISTRY)


def top(result) -> str:
    return f"{result.hits[0].metadata['scheme_id']}/{result.hits[0].metadata['section_key']}"


L, M, S, E, G = "hdfc-large-cap", "hdfc-mid-cap", "hdfc-small-cap", "hdfc-elss", "hdfc-gold-etf-fof"

ANSWERS = [
    ("What's the expense ratio of HDFC large cap mutual fund?", f"{L}/expense_ratio"),
    ("What is the exit load of HDFC Mid Cap?", f"{M}/exit_load"),
    ("Tell me the benchmark of HDFC small cap fund", f"{S}/benchmark"),
    ("Who is the fund manager of HDFC ELSS Tax Saver?", f"{E}/fund_manager"),
    ("What is the riskometer rating of HDFC Gold ETF fund of fund?", f"{G}/riskometer"),
    ("What is the lock-in period of HDFC ELSS?", f"{E}/elss_lock_in"),
    ("What is the minimum SIP for HDFC Large Cap?", f"{L}/minimum_sip"),
    ("How is HDFC Mid Cap taxed when I redeem?", f"{M}/tax"),
    # paraphrases that plain dense search got wrong
    ("What is the TER of HDFC Large Cap fund", f"{L}/expense_ratio"),
    ("What annual fee does HDFC Mid Cap charge?", f"{M}/expense_ratio"),
    ("Is there a penalty if I withdraw HDFC Small Cap early?", f"{S}/exit_load"),
    ("What's the least I can invest monthly in HDFC Large Cap?", f"{L}/minimum_sip"),
    ("what charges will I pay on HDFC Small Cap each year", f"{S}/expense_ratio"),
    ("What are the exit charges on HDFC Large Cap Fund?", f"{L}/exit_load"),
    ("who runs the HDFC Large Cap fund", f"{L}/fund_manager"),
    ("what is the risk grade of HDFC Large Cap", f"{L}/riskometer"),
    # no scheme needed
    ("What is the lock-in period for ELSS?", f"{E}/elss_lock_in"),
    ("Which ETF is the HDFC Gold fund of fund built on?", f"{G}/underlying_etf"),
]


@pytest.mark.parametrize(("question", "expected"), ANSWERS)
def test_routes_to_the_right_chunk(retriever, question, expected):
    result = retriever.retrieve(question)
    assert result.status == "answer", (result.reason, result.topic_scores)
    assert top(result) == expected


def test_help_questions_return_the_statement_articles(retriever):
    result = retriever.retrieve("How do I generate my CAS from CAMS?")
    assert result.status == "answer"
    assert top(result) == "groww-help-cas/statement_download"
    # naming a scheme must not hide the help article
    named = retriever.retrieve("How can I download my ELSS tax statement for HDFC ELSS?")
    assert named.status == "answer"
    assert {h.metadata["document_type"] for h in named.hits} == {"help_article"}


@pytest.mark.parametrize(
    "question",
    [
        "What's the expense ratio?",
        "What is the exit load?",
        "Who is the fund manager?",
        "What is the minimum SIP amount?",
        "What is the benchmark?",
    ],
)
def test_scheme_less_questions_are_ambiguous(retriever, question):
    result = retriever.retrieve(question)
    assert result.status == "ambiguous_scheme"
    assert len(result.candidate_scheme_ids) >= 4


@pytest.mark.parametrize(
    ("question", "reason"),
    [
        ("What is the expense ratio of SBI Bluechip Fund?", "unknown_scheme"),
        ("What is the exit load of HDFC Flexi Cap fund?", "unknown_scheme"),
        ("What is the NAV of HDFC Large Cap today?", "unsupported_attribute"),
        ("What is the AUM of HDFC Small Cap fund?", "unsupported_attribute"),
        ("What is the minimum SIP for HDFC Gold ETF FoF?", "topic_missing"),
        ("What is the weather in Mumbai today?", "topic_unplaced"),
        ("What is the capital of France?", "topic_unplaced"),
        ("Tell me a joke", "topic_unplaced"),
    ],
)
def test_not_covered_never_falls_back_to_the_nearest_chunk(retriever, question, reason):
    result = retriever.retrieve(question)
    assert result.status == "not_covered" and result.reason == reason
    assert result.hits == () and result.search_terms


def test_mixed_question_answers_the_supported_part(retriever):
    result = retriever.retrieve("What is the NAV and exit load of HDFC Mid Cap?")
    assert top(result) == f"{M}/exit_load" and result.unsupported_terms == ("nav",)
