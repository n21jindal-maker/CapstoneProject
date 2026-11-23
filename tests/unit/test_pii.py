"""
test_pii.py — Unit tests for the PII detection and redaction module.

Covers all 6 PII types with positive cases (must redact) and negative cases
(must NOT redact). Verifies ≥95% recall as required by the Phase 0 acceptance
criteria.
"""

from __future__ import annotations

import pytest

from src.core.pii import PIIRedactor, pii_redactor

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def r() -> PIIRedactor:
    return PIIRedactor()


# ── PAN ───────────────────────────────────────────────────────────────────────


class TestPAN:
    PAN_POSITIVES = [
        "My PAN is ABCDE1234F",
        "PAN: ZZZZZ9999Z",
        "PANNO ABCDE1234F for verification",
        "Tax filing for ABCPG1234D",
    ]

    PAN_NEGATIVES = [
        "The plan name is HDFC Large Cap",  # not a PAN
        "12345",
        "ABCDE",
    ]

    @pytest.mark.parametrize("text", PAN_POSITIVES)
    def test_pan_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[PAN-REDACTED]" in result.text, f"PAN not redacted in: {text!r}"
        assert "pan" in result.flags

    @pytest.mark.parametrize("text", PAN_NEGATIVES)
    def test_pan_not_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[PAN-REDACTED]" not in result.text, f"False positive PAN redaction in: {text!r}"


# ── Aadhaar ────────────────────────────────────────────────────────────────────


class TestAadhaar:
    AADHAAR_POSITIVES = [
        "My Aadhaar is 2345 6789 0123",
        "aadhaar number: 234567890123",
        "ID: 2345-6789-0123",
        "234567890123 is my UID",
    ]

    AADHAAR_NEGATIVES = [
        "Order ID 123456789",  # too short / starts with 1
        "12345678901",  # 11 digits only
        "PIN code 400001",
    ]

    @pytest.mark.parametrize("text", AADHAAR_POSITIVES)
    def test_aadhaar_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[AADHAAR-REDACTED]" in result.text, f"Aadhaar not redacted in: {text!r}"
        assert "aadhaar" in result.flags

    @pytest.mark.parametrize("text", AADHAAR_NEGATIVES)
    def test_aadhaar_not_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[AADHAAR-REDACTED]" not in result.text, f"False positive in: {text!r}"


# ── Phone ─────────────────────────────────────────────────────────────────────


class TestPhone:
    PHONE_POSITIVES = [
        "Call me at 9876543210",
        "Contact: +91 9876543210",
        "Phone: 09876543210",
        "mobile 8765432109",
        "+919876543210 is my number",
    ]

    PHONE_NEGATIVES = [
        "12345",
        "expense ratio 0.78%",
        "1234567",  # 7 digits — not a phone
    ]

    @pytest.mark.parametrize("text", PHONE_POSITIVES)
    def test_phone_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[PHONE-REDACTED]" in result.text, f"Phone not redacted in: {text!r}"
        assert "phone" in result.flags

    @pytest.mark.parametrize("text", PHONE_NEGATIVES)
    def test_phone_not_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[PHONE-REDACTED]" not in result.text, f"False positive in: {text!r}"


# ── Email ─────────────────────────────────────────────────────────────────────


class TestEmail:
    EMAIL_POSITIVES = [
        "Email me at user@example.com",
        "john.doe+tag@gmail.com is registered",
        "support@groww.in replied",
    ]

    EMAIL_NEGATIVES = [
        "No email here",
        "@ symbol alone",
    ]

    @pytest.mark.parametrize("text", EMAIL_POSITIVES)
    def test_email_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[EMAIL-REDACTED]" in result.text, f"Email not redacted in: {text!r}"
        assert "email" in result.flags

    @pytest.mark.parametrize("text", EMAIL_NEGATIVES)
    def test_email_not_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[EMAIL-REDACTED]" not in result.text, f"False positive in: {text!r}"


# ── OTP ───────────────────────────────────────────────────────────────────────


class TestOTP:
    OTP_POSITIVES = [
        "My OTP is 123456",
        "otp: 4321",
        "one time password 98765",
        "verification code 112233",
    ]

    @pytest.mark.parametrize("text", OTP_POSITIVES)
    def test_otp_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[OTP-REDACTED]" in result.text, f"OTP not redacted in: {text!r}"
        assert "otp" in result.flags


# ── Account Number ────────────────────────────────────────────────────────────


class TestAccountNumber:
    ACCOUNT_POSITIVES = [
        "Account number: 1234567890",
        "My acc no 123456789012",
        "account# 9876543210123",
        "4111111111111111",  # 16-digit standalone
    ]

    ACCOUNT_NEGATIVES = [
        "12345",  # too short
        "NAV: 123.45",
    ]

    @pytest.mark.parametrize("text", ACCOUNT_POSITIVES)
    def test_account_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[ACCOUNT-REDACTED]" in result.text, f"Account not redacted in: {text!r}"
        assert "account_number" in result.flags

    @pytest.mark.parametrize("text", ACCOUNT_NEGATIVES)
    def test_account_not_redacted(self, r: PIIRedactor, text: str) -> None:
        result = r.redact(text)
        assert "[ACCOUNT-REDACTED]" not in result.text, f"False positive in: {text!r}"


# ── Multi-PII ─────────────────────────────────────────────────────────────────


class TestMultiPII:
    def test_multiple_pii_in_one_text(self, r: PIIRedactor) -> None:
        text = "PAN ABCDE1234F, phone 9876543210, email test@ex.com"
        result = r.redact(text)
        assert "[PAN-REDACTED]" in result.text
        assert "[PHONE-REDACTED]" in result.text
        assert "[EMAIL-REDACTED]" in result.text
        assert len(result.flags) >= 3
        assert result.redaction_count >= 3

    def test_contains_pii_true(self, r: PIIRedactor) -> None:
        assert r.contains_pii("My PAN is ABCDE1234F") is True

    def test_contains_pii_false(self, r: PIIRedactor) -> None:
        assert r.contains_pii("The exit load is 1% if redeemed within 1 year.") is False

    def test_empty_string(self, r: PIIRedactor) -> None:
        result = r.redact("")
        assert result.text == ""
        assert result.flags == []
        assert result.redaction_count == 0

    def test_none_safe(self, r: PIIRedactor) -> None:
        # Should not crash on empty-ish inputs
        result = r.redact("   ")
        assert result.redaction_count == 0

    def test_scan_flags_no_redaction(self, r: PIIRedactor) -> None:
        """scan_flags should identify types without modifying text."""
        text = "PAN ABCDE1234F"
        flags = r.scan_flags(text)
        assert "pan" in flags
        # Original text unchanged
        assert "ABCDE1234F" in text

    def test_singleton_accessible(self) -> None:
        assert pii_redactor is not None
        result = pii_redactor.redact("test@example.com")
        assert "[EMAIL-REDACTED]" in result.text


# ── Recall check ──────────────────────────────────────────────────────────────


class TestRecall:
    """Verify ≥95% recall across all PII types (Phase 0 acceptance criterion)."""

    ALL_PII_CASES = [
        "ABCDE1234F",  # PAN
        "2345 6789 0123",  # Aadhaar
        "9876543210",  # Phone
        "user@example.com",  # Email
        "OTP is 123456",  # OTP
        "account number 1234567890",  # Account
    ]

    def test_recall_all_positives(self, r: PIIRedactor) -> None:
        detected = 0
        for text in self.ALL_PII_CASES:
            if r.contains_pii(text):
                detected += 1
        recall = detected / len(self.ALL_PII_CASES)
        assert recall >= 0.95, f"PII recall {recall:.0%} is below the 95% threshold"
