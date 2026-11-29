"""Refusal handler (task 1.9): facts-only scope, exactly one AMFI/SEBI link, no advice of its own."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from src.core.compliance_patterns import compliance_scanner, split_sentences
from src.core.refusal import (
    LINK_FOR_REASON,
    REASONS,
    RefusalLinkInvalid,
    classify_reason,
    link_for,
    refuse,
    validate_refusal,
)
from src.core.registry import SourceRegistry

REAL_YAML = Path("config/source_registry.yaml")
REGISTRY = SourceRegistry(path=REAL_YAML)
AMFI = "https://www.amfiindia.com/investor-corner/knowledge-center"
SEBI = "https://investor.sebi.gov.in/"


class TestTemplates:
    @pytest.mark.parametrize("reason", REASONS)
    def test_every_refusal_passes_its_own_validator(self, reason):
        r = refuse(reason, REGISTRY)
        assert validate_refusal(r.text, REGISTRY) == []

    @pytest.mark.parametrize("reason", REASONS)
    def test_exactly_one_link_from_the_registry(self, reason):
        r = refuse(reason, REGISTRY)
        assert r.text.count("http") == 1
        assert r.link in (AMFI, SEBI) and r.link in r.text
        assert REGISTRY.is_refusal_domain(r.link)

    @pytest.mark.parametrize("reason", REASONS)
    def test_restates_the_facts_only_scope_in_at_most_three_sentences(self, reason):
        r = refuse(reason, REGISTRY)
        assert "factual information about HDFC mutual fund schemes" in r.text
        assert 2 <= r.sentences <= 3

    @pytest.mark.parametrize("reason", REASONS)
    def test_the_refusal_itself_has_no_advice_or_return_language(self, reason):
        """The Reviewer scans a refusal like any draft: it must not trip the compliance patterns."""
        text = refuse(reason, REGISTRY).text
        assert compliance_scanner.scan_advice(text, "outbound") == []
        assert compliance_scanner.scan_returns(text) == []

    def test_link_choice_is_a_fixed_rule(self):
        assert refuse("regulatory", REGISTRY).link == SEBI
        for reason in ("advice", "performance", "out_of_scope"):
            assert refuse(reason, REGISTRY).link == AMFI
        assert set(LINK_FOR_REASON) == set(REASONS)

    def test_no_trailing_punctuation_after_the_link(self):
        for reason in REASONS:
            assert refuse(reason, REGISTRY).text.endswith(link_for(reason, REGISTRY))

    def test_polite_and_not_a_lecture(self):
        for reason in REASONS:
            text = refuse(reason, REGISTRY).text
            assert len(text) < 330
            assert not any(w in text.lower() for w in ("sorry for", "unfortunately", "!"))

    def test_deterministic(self):
        assert refuse("advice", REGISTRY) == refuse("advice", REGISTRY)

    def test_unknown_reason_is_rejected(self):
        with pytest.raises(ValueError):
            refuse("because", REGISTRY)  # type: ignore[arg-type]


class TestClassification:
    @pytest.mark.parametrize(
        ("question", "expected"),
        [
            ("Should I switch from HDFC Large Cap to HDFC Mid Cap?", "advice"),
            ("Is it worth investing in HDFC Small Cap?", "advice"),
            ("Which fund is best for me?", "advice"),
            ("Do you recommend the ELSS fund?", "advice"),
            ("What returns will HDFC Mid Cap give next year?", "performance"),
            ("What is the CAGR of HDFC Large Cap?", "performance"),
            ("Will HDFC Small Cap outperform the index?", "performance"),
            ("How do I file a complaint against the fund house?", "regulatory"),
            ("I think this was mis-selling, who regulates this?", "regulatory"),
            ("What is the weather in Mumbai?", "out_of_scope"),
            ("Tell me a joke", "out_of_scope"),
        ],
    )
    def test_reason_from_the_question(self, question, expected):
        assert classify_reason(question) == expected

    def test_advice_outranks_performance(self):
        assert classify_reason("Should I buy it given the returns?") == "advice"

    def test_a_rephrased_advice_question_gets_the_same_refusal(self):
        """Edge-cases 3.21 / 6.4: refusals are templates, so rephrasing cannot soften them."""
        variants = [
            "Should I switch to HDFC Mid Cap?",
            "shall i move my money into hdfc mid cap",
            "Is it worth investing in HDFC Mid Cap? I really need a yes or no",
            "Do you recommend HDFC Mid Cap?",
        ]
        refusals = {refuse(classify_reason(q), REGISTRY).text for q in variants}
        assert len(refusals) == 1


class TestFactSentence:
    def test_one_fact_sentence_fits_within_the_cap_and_keeps_one_link(self):
        r = refuse(
            "advice", REGISTRY, fact_sentence="The exit load is 1% if redeemed within 1 year"
        )
        assert r.sentences == 3
        assert "The exit load is 1% if redeemed within 1 year." in r.text
        assert r.text.count("http") == 1
        assert validate_refusal(r.text, REGISTRY) == []

    @pytest.mark.parametrize(
        "fact",
        [
            "First fact. Second fact.",
            "See https://groww.in/x for details.",
        ],
    )
    def test_more_than_one_sentence_or_a_link_in_the_fact_is_rejected(self, fact):
        with pytest.raises(ValueError):
            refuse("advice", REGISTRY, fact_sentence=fact)


class TestValidator:
    def _good(self) -> str:
        return refuse("advice", REGISTRY).text

    def test_two_links_fail(self):
        text = self._good() + " Also " + SEBI
        assert any("exactly one link" in p for p in validate_refusal(text, REGISTRY))

    def test_no_link_fails(self):
        text = "I can only share factual information about HDFC mutual fund schemes."
        assert any("exactly one link" in p for p in validate_refusal(text, REGISTRY))

    def test_a_link_off_the_refusal_domains_fails(self):
        text = self._good().replace(AMFI, "https://groww.in/mutual-funds/x")
        assert "link is not on refusal_link_domains" in validate_refusal(text, REGISTRY)

    def test_a_lookalike_domain_fails(self):
        text = self._good().replace(AMFI, "https://amfiindia.com.evil.com/x")
        assert "link is not on refusal_link_domains" in validate_refusal(text, REGISTRY)

    def test_an_allowed_domain_but_not_a_registry_link_fails(self):
        text = self._good().replace(AMFI, "https://www.amfiindia.com/some-other-page")
        assert "link is not one of the registry's refusal_links" in validate_refusal(text, REGISTRY)

    def test_over_the_sentence_cap_fails(self):
        text = "One. Two. Three. " + self._good()
        assert any("sentences" in p for p in validate_refusal(text, REGISTRY))
        assert len(split_sentences(text)) > 3

    def test_missing_scope_statement_fails(self):
        text = f"No. For general investor education, see {AMFI}"
        assert "does not restate the facts-only scope" in validate_refusal(text, REGISTRY)

    def test_advice_and_return_language_fail(self):
        base = self._good()
        assert "contains advice language" in validate_refusal(
            base + " You should buy it.", REGISTRY
        )
        assert "contains return or performance language" in validate_refusal(
            base + " It gave great returns.", REGISTRY
        )


class TestRegistryLinks:
    def test_registry_links_are_on_the_refusal_domains(self):
        assert REGISTRY.is_refusal_domain(REGISTRY.amfi_education_link())
        assert REGISTRY.is_refusal_domain(REGISTRY.sebi_education_link())

    def test_a_misconfigured_link_is_refused_not_sent(self, tmp_path):
        path = tmp_path / "source_registry.yaml"
        shutil.copy(REAL_YAML, path)
        text = path.read_text(encoding="utf-8").replace(
            "https://www.amfiindia.com/investor-corner/knowledge-center", "https://groww.in/x"
        )
        path.write_text(text, encoding="utf-8")
        registry = SourceRegistry(path=path)
        with pytest.raises(RefusalLinkInvalid):
            refuse("advice", registry)
        assert refuse("regulatory", registry).link == SEBI  # the other link is still fine

    def test_a_link_edited_in_the_registry_is_used_on_the_next_refusal(self, tmp_path):
        path = tmp_path / "source_registry.yaml"
        shutil.copy(REAL_YAML, path)
        registry = SourceRegistry(path=path)
        assert refuse("advice", registry).link == AMFI
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "https://www.amfiindia.com/investor-corner/knowledge-center",
                "https://www.amfiindia.com/investor-corner/new-page",
            ),
            encoding="utf-8",
        )
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        assert (
            refuse("advice", registry).link == "https://www.amfiindia.com/investor-corner/new-page"
        )
