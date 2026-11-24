"""
test_chunker.py — Chunker for the Groww corpus (plan task 1.2, "Chunking Strategy").

Runs the real parser over the trimmed spike fixtures with the production
registry entries, so the counts here are the ones ingestion will see.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from src.core.pii import PIIRedactor
from src.core.registry import SchemeSource, SourceRegistry
from src.ingestion.chunker import (
    LABEL_WORDS,
    ChunkedSource,
    ParseFailure,
    chunk_id_for,
    chunk_source,
    format_inr,
    format_lock_in,
)
from src.ingestion.fetcher import FetchedPage

FIXTURES = Path("tests/fixtures/groww")
REGISTRY = SourceRegistry(path=Path("config/source_registry.yaml"))
FETCHED_AT = datetime(2026, 11, 23, 20, 0, tzinfo=UTC)  # 24 Nov 2026 01:30 IST

FIXTURE_FOR = {
    "hdfc-large-cap": "hdfc-large-cap",
    "hdfc-mid-cap": "hdfc-mid-cap",
    "hdfc-small-cap": "hdfc-small-cap",
    "hdfc-elss": "hdfc-elss",
    "hdfc-gold-etf-fof": "hdfc-gold-etf-fof",
    "groww-help-elss-tax-statement": "help-elss-tax-statement",
    "groww-help-cas": "help-cas",
}


def next_data(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def html_for(data: dict | None) -> str:
    script = (
        ""
        if data is None
        else f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
    )
    return f"<html><body><h1>Page</h1>{script}</body></html>"


def fetched(source: SchemeSource, data: dict | None, at: datetime = FETCHED_AT) -> FetchedPage:
    return FetchedPage(
        scheme_id=source.scheme_id,
        source_url=source.source_url,
        final_url=source.source_url,
        status_code=200,
        content_type="text/html",
        html=html_for(data),
        fetched_at=at,
    )


def run(scheme_id: str, data: dict | None = None, **kwargs) -> ChunkedSource | ParseFailure:
    source = REGISTRY.get_scheme(scheme_id)
    data = next_data(FIXTURE_FOR[scheme_id]) if data is None else data
    return chunk_source(source, fetched(source, data), **kwargs)


@pytest.fixture(scope="module")
def corpus() -> dict[str, ChunkedSource]:
    results = {sid: run(sid) for sid in FIXTURE_FOR}
    assert all(isinstance(r, ChunkedSource) for r in results.values()), results
    return results


def sections(result: ChunkedSource) -> list[str]:
    return [c.section_key for c in result.chunks]


# ── Chunk set: one chunk per source per section, 47 in total ─────────────────

EQUITY = [
    "overview",
    "expense_ratio",
    "exit_load",
    "minimum_sip",
    "minimum_lumpsum",
    "riskometer",
    "benchmark",
    "fund_manager",
    "tax",
]


def test_current_registry_yields_exactly_47_chunks(corpus):
    assert sum(len(r.chunks) for r in corpus.values()) == 47


def test_section_set_per_source(corpus):
    assert sections(corpus["hdfc-large-cap"]) == EQUITY
    assert sections(corpus["hdfc-mid-cap"]) == EQUITY
    assert sections(corpus["hdfc-small-cap"]) == EQUITY
    assert sections(corpus["hdfc-elss"]) == [*EQUITY[:5], "elss_lock_in", *EQUITY[5:]]
    assert sections(corpus["hdfc-gold-etf-fof"]) == [
        "overview",
        "expense_ratio",
        "exit_load",
        "riskometer",
        "benchmark",
        "fund_manager",
        "underlying_etf",
        "tax",
    ]
    assert sections(corpus["groww-help-cas"]) == ["statement_download"]
    assert sections(corpus["groww-help-elss-tax-statement"]) == ["statement_download"]


def test_missing_topics_are_reported(corpus):
    missing = {sid: r.missing_topics for sid, r in corpus.items() if r.missing_topics}
    assert missing == {
        "hdfc-gold-etf-fof": ("minimum_sip", "minimum_lumpsum"),
        "hdfc-elss": ("section_80c",),
    }


def test_every_chunk_is_index_zero_today(corpus):
    assert {c.chunk_index for r in corpus.values() for c in r.chunks} == {0}


# ── Chunk text ────────────────────────────────────────────────────────────────


def test_golden_text_for_large_cap(corpus):
    texts = {c.section_key: c.text for c in corpus["hdfc-large-cap"].chunks}
    name = "HDFC Large Cap Fund Direct Growth"
    assert texts == {
        "overview": f"{name} — Fund house: HDFC Mutual Fund. Category: Equity – Large Cap. "
        "Plan: Direct Growth. Investment objective: The scheme seeks to provide long-term "
        "capital appreciation/income by investing predominantly in Large-Cap companies.",
        "expense_ratio": f"{name} — Expense ratio: 0.99%.",
        "exit_load": f"{name} — Exit load: Exit load of 1% if redeemed within 1 year.",
        "minimum_sip": f"{name} — Minimum SIP amount: ₹100.",
        "minimum_lumpsum": f"{name} — Minimum first investment: ₹100. "
        "Minimum additional investment: ₹100.",
        "riskometer": f"{name} — Riskometer: Very High. Category: Equity – Large Cap.",
        "benchmark": f"{name} — Benchmark: NIFTY 100 Total Return Index (NIFTY 100 TRI).",
        "fund_manager": f"{name} — Fund managers: Rahul Baijal (since 29 Jul 2022); "
        "Dhruv Muchhal (since 22 Jun 2023).",
        "tax": f"{name} — Tax implication: If you redeem within one year, returns are taxed "
        "at 20%. If you redeem after one year, returns exceeding Rs 1.25 lakh in a financial "
        "year are taxed at 12.5%. Stamp duty on investment: 0.005% (from July 1st, 2020).",
    }


def test_expense_ratio_shows_two_decimals_as_the_page_does(corpus):
    gold = {c.section_key: c.text for c in corpus["hdfc-gold-etf-fof"].chunks}
    assert gold["expense_ratio"].endswith("Expense ratio: 0.20%.")


def test_gold_fof_specific_chunks(corpus):
    gold = {c.section_key: c.text for c in corpus["hdfc-gold-etf-fof"].chunks}
    name = "HDFC Gold ETF Fund of Fund Direct Plan Growth"
    assert gold["underlying_etf"] == (
        f"{name} — Underlying fund: HDFC Gold ETF. Investment objective: The Scheme seeks to "
        "generate capital appreciation by investing in units of HDFC Gold Exchange Traded Fund."
    )
    assert gold["benchmark"] == f"{name} — Benchmark: Domestic Price of Gold."  # no repeat


def test_elss_lock_in_chunk(corpus):
    elss = {c.section_key: c.text for c in corpus["hdfc-elss"].chunks}
    assert (
        elss["elss_lock_in"]
        == "HDFC ELSS Tax Saver Fund Direct Plan Growth — Lock-in period: 3 years."
    )
    assert elss["exit_load"].endswith("Exit load: Nil.")


def test_help_article_chunk_is_title_then_steps(corpus):
    (chunk,) = corpus["groww-help-elss-tax-statement"].chunks
    assert chunk.text == (
        "What is a mutual funds ELSS report? — The ELSS (Equity Linked Savings Scheme) report "
        "shows your purchases in ELSS mutual funds and the total amount you invested in the "
        "selected financial year. Here's how you can download it: 1. Go to your profile. "
        "2. Select the 'Reports' option. 3. Under 'Tax', find 'Mutual Fund - ELSS statement'. "
        "4. Click on 'Download'. Note: The password to open the report is your PAN number in "
        "capital letters."
    )
    assert chunk.document_type == "help_article"
    assert chunk.scheme_id == "groww-help-elss-tax-statement"


def test_every_chunk_starts_with_its_scheme_name(corpus):
    for sid, result in corpus.items():
        if REGISTRY.get_scheme(sid).is_scheme_independent:
            continue
        for chunk in result.chunks:
            assert chunk.text.startswith(REGISTRY.get_scheme(sid).scheme_name + " — ")


# ── Labels, never claims ─────────────────────────────────────────────────────

_TOKEN = re.compile(r"[A-Za-z][A-Za-z'\-]*|\d[\d,.]*")
_MONTHS = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}


def _resolve(record: dict, path: str) -> list:
    """'a.b', 'a[0].b', 'a[].b' → the values at that path."""
    values = [record]
    for part in path.split("."):
        name, _, index = part.partition("[")
        values = [v.get(name) for v in values if isinstance(v, dict)]
        if index == "]":
            values = [item for v in values if isinstance(v, list) for item in v]
        elif index:
            n = int(index.rstrip("]"))
            values = [v[n] for v in values if isinstance(v, list) and len(v) > n]
    return values


_REDACTION = re.compile(r"\[[A-Z]+-REDACTED\]")


def _tokens(text: str) -> set[str]:
    text = _REDACTION.sub(" ", text)  # PII placeholders are not claims
    return {t.lower().strip(".,") for t in _TOKEN.findall(text)}


def test_chunk_text_contains_only_labels_and_source_values(corpus):
    for sid, result in corpus.items():
        page_props = next_data(FIXTURE_FOR[sid])["props"]["pageProps"]
        record = page_props.get("mfServerSideData") or page_props
        for chunk in result.chunks:
            allowed = set(LABEL_WORDS) | _MONTHS
            for path in chunk.source_fields:
                for value in _resolve(record, path):
                    allowed |= _tokens(re.sub(r"<[^>]+>", " ", str(value)))
            extra = {t for t in _tokens(chunk.text) - allowed if not t[0].isdigit()}
            assert not extra, f"{sid}/{chunk.section_key} adds words not in its source: {extra}"


def test_the_claims_check_catches_an_invented_sentence(corpus, monkeypatch):
    # The spike prototype added this sentence; the check above must catch it.
    chunk = next(c for c in corpus["hdfc-elss"].chunks if c.section_key == "elss_lock_in")
    invented = chunk.text + " Units cannot be redeemed before the lock-in ends."
    record = next_data("hdfc-elss")["props"]["pageProps"]["mfServerSideData"]
    allowed = set(LABEL_WORDS) | _MONTHS
    for path in chunk.source_fields:
        for value in _resolve(record, path):
            allowed |= _tokens(str(value))
    assert {"units", "cannot", "redeemed", "ends"} <= _tokens(invented) - allowed


def test_stale_and_wrong_fields_never_reach_chunk_text(corpus):
    text = " ".join(c.text for r in corpus.values() for c in r.chunks)
    for stale in ("Prashant Jain", "Vinay Kulkarni", "Krishan Daga", "Moderately High", "Contra"):
        assert stale not in text
    for volatile in ("NAV", "AUM", "₹1,277.91", "Rating"):
        assert volatile not in text


# ── Metadata ──────────────────────────────────────────────────────────────────


def test_chunk_metadata(corpus):
    chunk = next(c for c in corpus["hdfc-large-cap"].chunks if c.section_key == "expense_ratio")
    assert chunk.scheme_id == "hdfc-large-cap"
    assert chunk.source_url == "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth"
    assert chunk.document_type == "scheme_page"
    assert chunk.fetched_on == date(2026, 11, 24)  # IST date of FETCHED_AT
    assert chunk.as_of == date(2026, 11, 19)
    assert chunk.source_fields == (
        "scheme_name",
        "expense_ratio",
        "historic_fund_expense[0].as_on_date",
    )


def test_chunk_id_is_deterministic(corpus):
    chunk = corpus["hdfc-large-cap"].chunks[0]
    expected = hashlib.sha256(b"hdfc-large-cap|overview|0").hexdigest()[:16]
    assert chunk.chunk_id == chunk_id_for("hdfc-large-cap", "overview", 0) == expected


def test_content_hash_is_sha256_of_normalised_text(corpus):
    for result in corpus.values():
        for chunk in result.chunks:
            assert chunk.text == " ".join(chunk.text.split())
            assert chunk.content_hash == hashlib.sha256(chunk.text.encode()).hexdigest()


def test_two_parses_give_identical_chunks():
    assert run("hdfc-mid-cap") == run("hdfc-mid-cap")


def test_as_of_change_alone_leaves_content_hash_unchanged():
    data = next_data("hdfc-large-cap")
    later = copy.deepcopy(data)
    later["props"]["pageProps"]["mfServerSideData"]["historic_fund_expense"][0]["as_on_date"] = (
        "2026-11-26T00:00:00"
    )
    before = {c.section_key: c for c in run("hdfc-large-cap", data).chunks}
    after = {c.section_key: c for c in run("hdfc-large-cap", later).chunks}
    assert after["expense_ratio"].as_of == date(2026, 11, 26)
    assert after["expense_ratio"].content_hash == before["expense_ratio"].content_hash


def test_volatile_fields_do_not_change_any_hash():
    data = next_data("hdfc-large-cap")
    later = copy.deepcopy(data)
    record = later["props"]["pageProps"]["mfServerSideData"]
    record.update(nav=1300.5, nav_date="30-Nov-2026", aum=40000.0)
    record["return_stats"][0]["return1y"] = 99.9
    before = [c.content_hash for c in run("hdfc-large-cap", data).chunks]
    assert [c.content_hash for c in run("hdfc-large-cap", later).chunks] == before


def test_ratio_change_changes_only_the_expense_ratio_chunk():
    data = next_data("hdfc-large-cap")
    later = copy.deepcopy(data)
    record = later["props"]["pageProps"]["mfServerSideData"]
    record["expense_ratio"] = "1.00"
    record["historic_fund_expense"][0]["expense_ratio"] = 1.0
    before = {c.section_key: c.content_hash for c in run("hdfc-large-cap", data).chunks}
    after = {c.section_key: c.content_hash for c in run("hdfc-large-cap", later).chunks}
    assert [k for k in before if before[k] != after[k]] == ["expense_ratio"]


# ── PII scan at chunk time ───────────────────────────────────────────────────


def test_cas_sender_email_is_redacted(corpus):
    result = corpus["groww-help-cas"]
    (chunk,) = result.chunks
    assert "donotreply@camsonline.com" not in chunk.text
    assert "[EMAIL-REDACTED]" in chunk.text
    assert result.pii_redactions == 1


def test_no_chunk_contains_pii(corpus):
    redactor = PIIRedactor()
    for result in corpus.values():
        for chunk in result.chunks:
            assert not redactor.contains_pii(chunk.text), (chunk.scheme_id, chunk.section_key)
    assert sum(r.pii_redactions for r in corpus.values()) == 1  # only the CAS email


# ── Splitting oversized chunks ───────────────────────────────────────────────


def test_oversized_chunk_splits_at_item_boundaries_and_each_part_stands_alone():
    result = run("groww-help-cas", max_chars=200)
    assert isinstance(result, ChunkedSource)
    assert len(result.chunks) > 1
    assert [c.chunk_index for c in result.chunks] == list(range(len(result.chunks)))
    title = "How do I generate my Consolidated Account Statement (CAS) from CAMS? — "
    for chunk in result.chunks:
        assert chunk.text.startswith(title)
        assert chunk.section_key == "statement_download"
    joined = " ".join(c.text.removeprefix(title) for c in result.chunks)
    assert joined == run("groww-help-cas").chunks[0].text.removeprefix(title)
    assert len({c.chunk_id for c in result.chunks}) == len(result.chunks)


# ── Failures ──────────────────────────────────────────────────────────────────


def test_page_without_next_data_is_a_parse_failure():
    source = REGISTRY.get_scheme("hdfc-large-cap")
    result = chunk_source(source, fetched(source, None))
    assert isinstance(result, ParseFailure)
    assert result.code == "ingestion_parse_empty"
    assert result.scheme_id == "hdfc-large-cap"
    assert "__NEXT_DATA__" in result.detail


def test_record_with_no_usable_section_is_a_parse_failure():
    data = {"props": {"pageProps": {"mfServerSideData": {"scheme_name": "HDFC Large Cap"}}}}
    result = run("hdfc-large-cap", data)
    assert isinstance(result, ParseFailure)
    assert "no chunks" in result.detail


def test_help_article_with_null_content_is_a_parse_failure():
    data = {"props": {"pageProps": {"initialLandingData": [{}, None]}}}
    assert isinstance(run("groww-help-cas", data), ParseFailure)


def test_unknown_document_type_is_a_parse_failure():
    source = REGISTRY.get_scheme("hdfc-large-cap").model_copy(update={"document_type": "factsheet"})
    result = chunk_source(source, fetched(source, next_data("hdfc-large-cap")))
    assert isinstance(result, ParseFailure)
    assert "factsheet" in result.detail


# ── Formatting helpers ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("amount", "text"),
    [(100, "₹100"), (1000, "₹1,000"), (100000, "₹1,00,000"), (12345678, "₹1,23,45,678")],
)
def test_format_inr_uses_indian_grouping(amount, text):
    assert format_inr(amount) == text


@pytest.mark.parametrize(
    ("lock_in", "text"),
    [
        ((3, 0, 0), "3 years"),
        ((1, 0, 0), "1 year"),
        ((0, 6, 0), "6 months"),
        ((1, 1, 1), "1 year 1 month 1 day"),
    ],
)
def test_format_lock_in(lock_in, text):
    assert format_lock_in(lock_in) == text
