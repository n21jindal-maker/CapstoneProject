"""
test_parser.py — Groww page parser (plan task 1.2; mapping in Docs/source-mapping.md).

Fixtures in tests/fixtures/groww/ are trimmed from the 2026-11-24 spike pages:
only the mapped fields plus the known trap fields (stale fund_manager, nfo_risk,
"Contra" category_info, returns, historic exit loads).
"""

from __future__ import annotations

import copy
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from src.ingestion.parser import (
    PARSE_EMPTY_CODE,
    FundManager,
    ParseEmpty,
    parse_help_article,
    parse_scheme_page,
)

FIXTURES = Path("tests/fixtures/groww")


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def page(next_data: dict | str) -> str:
    body = next_data if isinstance(next_data, str) else json.dumps(next_data)
    return (
        "<html><head><title>t</title></head><body><h1>Fund</h1>"
        f'<script id="__NEXT_DATA__" type="application/json">{body}</script></body></html>'
    )


def record(name: str) -> dict:
    return copy.deepcopy(load(name)["props"]["pageProps"]["mfServerSideData"])


def with_record(rec: dict) -> str:
    return page({"props": {"pageProps": {"mfServerSideData": rec}}})


# ── Page extraction → ingestion_parse_empty ──────────────────────────────────


@pytest.mark.parametrize(
    "html",
    [
        "<html><body><h1>Redesigned page</h1></body></html>",
        page("{not json"),
        page({"props": {"pageProps": {}}}),
        page({"props": {"pageProps": {"mfServerSideData": None}}}),
        page({"props": {"pageProps": {"mfServerSideData": {"nav": 10}}}}),  # no scheme_name
    ],
    ids=["no-next-data", "invalid-json", "no-record", "null-record", "no-scheme-name"],
)
def test_unusable_scheme_page_raises_parse_empty(html: str):
    with pytest.raises(ParseEmpty) as exc:
        parse_scheme_page(html)
    assert exc.value.code == PARSE_EMPTY_CODE == "ingestion_parse_empty"
    assert exc.value.detail


# ── Field mapping (source-mapping §3) ────────────────────────────────────────


@pytest.fixture(scope="module")
def large_cap():
    return parse_scheme_page(page(load("hdfc-large-cap")))


def test_overview_fields(large_cap):
    assert large_cap.scheme_name == "HDFC Large Cap Fund Direct Growth"
    assert large_cap.fund_house == "HDFC Mutual Fund"
    assert large_cap.category == "Equity"
    assert large_cap.sub_category == "Large Cap"
    assert large_cap.plan == "Direct Growth"
    assert large_cap.objective.startswith("The scheme seeks to provide long-term capital")


def test_expense_ratio_and_its_as_of_date(large_cap):
    assert large_cap.expense_ratio == Decimal("0.99")
    assert large_cap.expense_ratio_as_of == date(2026, 11, 19)


def test_exit_load_is_the_current_value_not_history(large_cap):
    assert large_cap.exit_load == "Exit load of 1% if redeemed within 1 year"


def test_minimums(large_cap):
    assert (large_cap.min_sip, large_cap.min_first, large_cap.min_additional) == (100, 100, 100)


def test_riskometer_comes_from_return_stats_not_nfo_risk(large_cap):
    assert large_cap.riskometer == "Very High"


def test_benchmark_has_both_forms(large_cap):
    assert large_cap.benchmark_name == "NIFTY 100 Total Return Index"
    assert large_cap.benchmark_short == "NIFTY 100 TRI"


def test_fund_managers_come_from_details_not_the_stale_field(large_cap):
    assert large_cap.fund_managers == (
        FundManager("Rahul Baijal", date(2022, 7, 29)),
        FundManager("Dhruv Muchhal", date(2023, 6, 22)),
    )
    assert "Prashant Jain" not in repr(large_cap)


def test_manager_start_date_is_converted_to_ist_before_taking_the_date():
    rec = record("hdfc-large-cap")
    rec["fund_manager_details"] = [{"person_name": "A", "date_from": "2023-06-21T18:30:00.000Z"}]
    facts = parse_scheme_page(with_record(rec))
    assert facts.fund_managers[0].since == date(2023, 6, 22)


def test_tax_uses_only_tax_impact_from_category_info(large_cap):
    assert large_cap.tax_impact.startswith(
        "If you redeem within one year, returns are taxed at 20%."
    )
    assert large_cap.stamp_duty == "0.005% (from July 1st, 2020)"
    assert "Contra" not in repr(large_cap)  # category_info's wrong labels never leak


def test_no_lock_in_or_underlying_fund_on_an_equity_fund(large_cap):
    assert large_cap.lock_in is None
    assert large_cap.underlying_fund is None


def test_elss_lock_in_and_nil_exit_load():
    elss = parse_scheme_page(page(load("hdfc-elss")))
    assert elss.lock_in == (3, 0, 0)
    assert elss.exit_load == "Nil"
    assert (elss.min_sip, elss.min_first, elss.min_additional) == (500, 500, 500)


def test_gold_fof_minimums_are_missing_not_zero_and_underlying_fund_is_found():
    gold = parse_scheme_page(page(load("hdfc-gold-etf-fof")))
    assert (gold.min_sip, gold.min_first, gold.min_additional) == (None, None, None)
    assert gold.underlying_fund == "HDFC Gold ETF"
    assert gold.riskometer == "High"


# ── Missing-value rules ──────────────────────────────────────────────────────


@pytest.mark.parametrize("blank", [None, "", "  ", "--"])
def test_blank_values_count_as_missing(blank):
    rec = record("hdfc-large-cap")
    rec["exit_load"] = blank
    rec["benchmark_name"] = blank
    rec["benchmark"] = blank
    assert parse_scheme_page(with_record(rec)).exit_load is None
    assert parse_scheme_page(with_record(rec)).benchmark_name is None


def test_zero_minimum_counts_as_missing_even_when_allowed():
    rec = record("hdfc-large-cap")
    rec["min_sip_investment"] = 0
    assert parse_scheme_page(with_record(rec)).min_sip is None


def test_sip_minimum_needs_sip_allowed():
    rec = record("hdfc-large-cap")
    rec["sip_allowed"] = False
    facts = parse_scheme_page(with_record(rec))
    assert facts.min_sip is None
    assert facts.min_first == 100  # lump sum still allowed


def test_missing_return_stats_leaves_riskometer_missing_rather_than_using_nfo_risk():
    rec = record("hdfc-large-cap")
    rec["return_stats"] = []
    facts = parse_scheme_page(with_record(rec))
    assert facts.riskometer is None
    assert "Moderately High" not in repr(facts)


def test_as_of_date_dropped_when_history_disagrees_with_current_ratio():
    rec = record("hdfc-large-cap")
    rec["historic_fund_expense"][0]["expense_ratio"] = 1.5
    facts = parse_scheme_page(with_record(rec))
    assert facts.expense_ratio == Decimal("0.99")
    assert facts.expense_ratio_as_of is None


def test_unparseable_expense_ratio_is_missing():
    rec = record("hdfc-large-cap")
    rec["expense_ratio"] = "n/a"
    assert parse_scheme_page(with_record(rec)).expense_ratio is None


def test_minor_mutual_fund_holding_is_not_an_underlying_fund():
    rec = record("hdfc-large-cap")
    rec["holdings"].append(
        {"company_name": "HDFC Liquid Fund", "nature_name": "MF", "corpus_per": 2.1}
    )
    assert parse_scheme_page(with_record(rec)).underlying_fund is None


def test_manager_without_a_name_is_skipped():
    rec = record("hdfc-large-cap")
    rec["fund_manager_details"].append({"person_name": "", "date_from": "2020-01-01T00:00:00Z"})
    assert len(parse_scheme_page(with_record(rec)).fund_managers) == 2


# ── Help articles ─────────────────────────────────────────────────────────────


def test_help_article_steps_are_numbered_in_list_order():
    article = parse_help_article(page(load("help-elss-tax-statement")))
    assert article.title == "What is a mutual funds ELSS report?"
    assert article.items == (
        "The ELSS (Equity Linked Savings Scheme) report shows your purchases in ELSS mutual "
        "funds and the total amount you invested in the selected financial year.",
        "Here's how you can download it:",
        "1. Go to your profile.",
        "2. Select the 'Reports' option.",
        "3. Under 'Tax', find 'Mutual Fund - ELSS statement'.",
        "4. Click on 'Download'.",
        "Note: The password to open the report is your PAN number in capital letters.",
    )


def test_help_article_nested_list_joins_into_its_step_and_ui_prompt_is_dropped():
    article = parse_help_article(page(load("help-cas")))
    assert article.items[0] == "To get your CAS, follow these steps:"
    assert article.items[1] == "1. Visit the official CAMS website."
    assert article.items[4] == (
        "4. Enter the following details: Statement Type: Detailed; Period: Specific Period "
        "(From 1st Jan 1990 to the present date); Folio Listing: With zero balance folios; "
        "Email ID: Linked to your investments; Password: PAN number in uppercase"
    )
    assert article.items[-1].startswith("6. You'll receive your CAS via email from")
    assert not any("button below" in item for item in article.items)


@pytest.mark.parametrize(
    "landing",
    [[{"superCategory": []}, None], [{"superCategory": []}], [{}, {"questionTitle": "T"}]],
    ids=["null-article", "no-article", "no-answer"],
)
def test_help_article_without_content_raises_parse_empty(landing):
    # The MF capital-gains article (--50) returns initialLandingData[1] = null.
    html = page({"props": {"pageProps": {"initialLandingData": landing}}})
    with pytest.raises(ParseEmpty):
        parse_help_article(html)
