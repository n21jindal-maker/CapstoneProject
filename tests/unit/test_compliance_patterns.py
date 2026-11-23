"""Positive AND negative cases for every compliance rule (architecture §9.1)."""

from __future__ import annotations

import pytest

from src.core.compliance_patterns import compliance_scanner as scanner
from src.core.compliance_patterns import split_sentences


class TestFeePercentRule:
    @pytest.mark.parametrize(
        "text",
        [
            "Exit load: 1% if redeemed within 1 year from the date of allotment.",
            "The expense ratio of the Direct Plan is 0.78% per annum.",
            "What is the exit load %?",
            "Stamp duty of 0.005% applies to purchases.",
            "The TER is 0.45%.",
        ],
    )
    def test_fee_percentages_are_allowed(self, text):
        assert scanner.scan_returns(text) == []

    @pytest.mark.parametrize(
        "text",
        [
            "The fund delivered 18% last year.",
            "Expect around 12 percent a year.",
            "Exit load is nil. It grew 20% though.",  # the % is in a sentence without a fee term
        ],
    )
    def test_other_percentages_are_flagged(self, text):
        assert scanner.scan_returns(text)


class TestReturnsPatterns:
    @pytest.mark.parametrize(
        "text",
        [
            "What returns can I expect?",
            "Its 5-year CAGR is strong.",
            "This fund is better than HDFC Mid Cap.",
            "It outperformed the index.",
            "The scheme gained a lot this year.",
            "Will the NAV go up next month? The NAV will rise.",
            "Annualised performance looks good.",
        ],
    )
    def test_flagged(self, text):
        assert scanner.scan_returns(text)

    @pytest.mark.parametrize(
        "text",
        [
            "The benchmark is the NIFTY 100 TRI.",
            "ELSS has a lock-in period of 3 years.",
            "You can download your capital-gains statement from the Reports section.",
        ],
    )
    def test_not_flagged(self, text):
        assert scanner.scan_returns(text) == []


class TestAdviceLanguage:
    @pytest.mark.parametrize(
        "text",
        [
            "You should stay invested for the long term.",
            "We recommend switching to a large-cap fund.",
            "Consider redeeming after the exit-load period.",
            "Now is a good time to invest.",
            "This is a good fund for beginners.",
        ],
    )
    def test_outbound_flagged(self, text):
        assert scanner.scan_advice(text, mode="outbound")

    @pytest.mark.parametrize(
        "text",
        [
            "An exit load of 1% applies if units are redeemed within 1 year.",
            "You can buy units through SIP or lump sum.",
            "Units can be sold after the 3-year lock-in ends.",
        ],
    )
    def test_factual_redeem_buy_sell_not_flagged(self, text):
        assert scanner.scan_advice(text, mode="outbound") == []

    @pytest.mark.parametrize(
        "text",
        [
            "Should I redeem my units?",
            "Is this fund good?",
            "Which fund is better for me?",
            "Is it worth investing now?",
            "What do you recommend?",
        ],
    )
    def test_inbound_requests_flagged(self, text):
        assert scanner.scan_advice(text, mode="inbound")

    @pytest.mark.parametrize(
        "text",
        [
            "What is the exit load for HDFC Mid Cap?",
            "How do I download my statement?",
            "What is the minimum SIP amount?",
        ],
    )
    def test_inbound_fact_questions_not_flagged(self, text):
        assert scanner.scan_advice(text, mode="inbound") == []


class TestSentenceSplitter:
    def test_decimal_does_not_split(self):
        assert len(split_sentences("The expense ratio is 0.78%. Exit load is 1%.")) == 2

    def test_abbreviation_does_not_split(self):
        assert len(split_sentences("Minimum SIP is approx. Rs. 100 per month.")) == 1

    def test_url_does_not_split(self):
        text = "See https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth for details."
        assert len(split_sentences(text)) == 1

    def test_question_and_exclamation(self):
        assert len(split_sentences("Is it covered? Yes! It is.")) == 3
