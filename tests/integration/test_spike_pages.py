"""
test_spike_pages.py — Parser + chunker over the real pages saved by spike 1.0.

data/spike/ is git-ignored (third-party content), so these tests skip in CI and
run wherever the spike data exists. They check what the trimmed fixtures cannot:
the full 0.4–0.5 MB pages parse, the registry yields 47 chunks, and the chunked
values match what each page visibly displays (source-mapping §3 "Page label").
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from src.core.registry import SourceRegistry
from src.ingestion.chunker import ChunkedSource, chunk_source
from src.ingestion.fetcher import FetchedPage
from src.ingestion.parser import parse_help_article, parse_scheme_page

SPIKE = Path("data/spike")
REGISTRY = SourceRegistry(path=Path("config/source_registry.yaml"))
PAGES = {
    **{s.scheme_id: SPIKE / "pages" / f"{s.scheme_id}.html" for s in REGISTRY.active_schemes()},
    "groww-help-elss-tax-statement": SPIKE / "help" / "help1.html",
    "groww-help-cas": SPIKE / "help" / "help2.html",
}

pytestmark = pytest.mark.skipif(
    not all(p.exists() for p in PAGES.values()), reason="spike pages not present (data/spike/)"
)


def _html(scheme_id: str) -> str:
    return PAGES[scheme_id].read_text(encoding="utf-8")


def _visible_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return " ".join(soup.get_text(" ").split())


@pytest.fixture(scope="module")
def corpus() -> dict[str, ChunkedSource]:
    out = {}
    for source in REGISTRY.active_sources():
        page = FetchedPage(
            scheme_id=source.scheme_id,
            source_url=source.source_url,
            final_url=source.source_url,
            status_code=200,
            content_type="text/html; charset=utf-8",
            html=_html(source.scheme_id),
            fetched_at=datetime(2026, 11, 24, 8, 49, tzinfo=UTC),
        )
        out[source.scheme_id] = chunk_source(source, page)
    return out


def test_real_pages_yield_the_planned_47_chunks(corpus):
    assert all(isinstance(r, ChunkedSource) for r in corpus.values()), corpus
    assert sum(len(r.chunks) for r in corpus.values()) == 47


def test_only_the_expected_topics_are_missing(corpus):
    missing = {sid: r.missing_topics for sid, r in corpus.items() if r.missing_topics}
    assert missing == {
        "hdfc-gold-etf-fof": ("minimum_sip", "minimum_lumpsum"),
        "hdfc-elss": ("section_80c",),
    }


@pytest.mark.parametrize("scheme_id", [s.scheme_id for s in REGISTRY.active_schemes()])
def test_parsed_values_match_what_the_page_displays(scheme_id):
    html = _html(scheme_id)
    shown = _visible_text(html)
    facts = parse_scheme_page(html)

    assert f"Expense ratio {facts.expense_ratio:.2f}%" in shown
    assert f"{facts.riskometer} Risk" in shown
    assert f"Fund benchmark {facts.benchmark_name}" in shown
    assert facts.exit_load in shown
    for manager in facts.fund_managers:
        assert f"{manager.name} {manager.since:%b %Y} - Present" in shown
    if facts.min_sip:
        assert f"Min. for SIP ₹{facts.min_sip:,}" in shown
    else:
        assert "Min. for SIP --" in shown
    assert facts.tax_impact in shown


def test_help_article_items_match_the_visible_text():
    for sid in ("groww-help-elss-tax-statement", "groww-help-cas"):
        html = _html(sid)
        shown = _visible_text(html)
        article = parse_help_article(html)
        assert article.title in shown
        for item in article.items:
            # "4. Enter …: A; B" → the step's own text and each nested item, as shown
            for piece in re.sub(r"^\d+\. ", "", item).split("; "):
                # Cloudflare obfuscates emails in the HTML; the JSON keeps them.
                piece = re.sub(r"\S+@\S+\.\w+", "[email protected]", piece)
                assert piece in shown, piece
