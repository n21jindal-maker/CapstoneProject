"""Theme taxonomy loader and agent I/O contracts (Phase 0 carry-over 0.15)."""

from __future__ import annotations

from datetime import date

import pytest
import yaml
from pydantic import ValidationError

from src.core.contracts import (
    Citation,
    ComplianceFlags,
    DraftOut,
    FactsResult,
    ReviewResult,
    RoutingNote,
)
from src.core.taxonomy import DEFAULT_PATH, Taxonomy, taxonomy

CITE = Citation(
    url="https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
    last_checked=date(2026, 11, 21),
    content_hash="abc",
)
ROUTE = RoutingNote(team="Support · Fees", priority="P3", reason="one-off")


class TestTaxonomy:
    def test_five_reportable_themes_plus_other_and_generic_feedback(self):
        assert len(taxonomy.reportable_themes) == 5
        assert taxonomy.version == 2
        assert "other" not in taxonomy.reportable_themes
        assert "generic_feedback" not in taxonomy.reportable_themes

    def test_the_v1_areas_are_account_money_subtopics(self):
        for sub in ("kyc", "sip_payments", "withdrawals", "statements_tax"):
            assert taxonomy.is_valid_cluster_key(f"account_money:{sub}")

    def test_both_special_themes_are_required(self):
        data = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
        del data["themes"]["generic_feedback"]
        with pytest.raises(ValidationError, match="generic_feedback"):
            Taxonomy.model_validate(data)

    def test_cluster_keys(self):
        assert taxonomy.is_valid_cluster_key("fees_charges:exit_load")
        assert taxonomy.is_valid_cluster_key("fees_charges:brokerage")
        assert not taxonomy.is_valid_cluster_key("fees_charges:made_up")
        assert not taxonomy.is_valid_cluster_key("onboarding_kyc:general")  # a v1 theme

    @pytest.mark.parametrize(
        ("question", "expected"),
        [
            ("Why was I charged an exit load?", ["exit_load"]),
            ("What is the TER of this fund?", ["expense_ratio"]),
            ("exit load and expense ratio both?", ["exit_load", "expense_ratio"]),
            ("How do I download my statement?", []),
            ("Is there a charge for SIP?", []),  # other_charges has no keywords
            ("brokerage is too high", []),  # brokerage has none: the corpus has no brokerage page
            ("Can I enter later?", []),  # "ter" must match as a word only
        ],
    )
    def test_fee_topic_matching(self, question, expected):
        assert taxonomy.match_fee_topics(question) == expected

    def test_overlapping_fee_keywords_rejected(self):
        data = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
        data["themes"]["fees_charges"]["subtopics"]["stamp_duty"]["keywords"].append("exit load")
        with pytest.raises(ValidationError, match="both"):
            Taxonomy.model_validate(data)

    def test_more_than_five_reportable_themes_rejected(self):
        data = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
        data["themes"]["app_bugs"] = {
            "label": "x",
            "description": "x",
            "subtopics": {"general": {}},
        }
        with pytest.raises(ValidationError, match="at most 5"):
            Taxonomy.model_validate(data)


class TestContracts:
    def test_answered_needs_citation(self):
        with pytest.raises(ValidationError):
            FactsResult(status="answered", answer="1% within 1 year")

    def test_not_covered_needs_search_terms(self):
        with pytest.raises(ValidationError):
            FactsResult(status="not_covered")
        assert FactsResult(status="not_covered", search_terms=["exit load gold etf"])

    def test_answered_ok(self):
        r = FactsResult(status="answered", answer="Exit load is 1% within 1 year.", citation=CITE)
        assert r.citation.last_checked == date(2026, 11, 21)

    def test_answer_draft_requires_citation(self):
        with pytest.raises(ValidationError):
            DraftOut(draft_type="answer", reply_text="x", routing=ROUTE)

    def test_not_covered_and_clarify_drafts_need_no_citation(self):
        DraftOut(draft_type="not_covered", reply_text="Not covered.", routing=ROUTE)
        DraftOut(draft_type="clarify", reply_text="Which scheme?", routing=ROUTE)

    def test_canonical_draft_names_explainer(self):
        with pytest.raises(ValidationError):
            DraftOut(draft_type="canonical_answer", reply_text="x", citation=CITE, routing=ROUTE)

    def test_review_result_consistency(self):
        with pytest.raises(ValidationError):
            ReviewResult(status="hard_fail")
        with pytest.raises(ValidationError):
            ReviewResult(status="pass", failures=["pii"])

    def test_compliance_clean(self):
        assert ComplianceFlags().clean
        assert not ComplianceFlags(flags=frozenset({"advice"})).clean

    def test_contracts_are_immutable(self):
        with pytest.raises(ValidationError):
            CITE.url = "https://example.com"
