"""
pii.py — PII detection and redaction module.

This module is the FIRST line of defence. It MUST be called before any agent,
log entry, store write, or UI display ever sees user-submitted text or review
text.

Patterns covered (per architecture §9 and §10):
  1. PAN number          (Indian Permanent Account Number)
  2. Aadhaar number      (Indian national ID)
  3. Phone number        (Indian mobile and landline formats)
  4. Email address
  5. OTP                 (One-Time Password — contextual)
  6. Bank account number (generic numeric patterns in financial context)

Usage
-----
    from src.core.pii import PIIRedactor

    redactor = PIIRedactor()
    result = redactor.redact("My PAN is ABCDE1234F and phone is 9876543210")
    # result.text  → "My PAN is [PAN-REDACTED] and phone is [PHONE-REDACTED]"
    # result.flags → ["pan", "phone"]

    # Quick boolean check
    if redactor.contains_pii(text):
        ...
"""

from __future__ import annotations

import re
from typing import NamedTuple

# ── Compiled regex patterns ────────────────────────────────────────────────────

# PAN: 5 uppercase letters, 4 digits, 1 uppercase letter  (e.g. ABCDE1234F)
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")

# Aadhaar: 12 digits, optionally space- or hyphen-separated in groups of 4
_AADHAAR_RE = re.compile(r"\b[2-9]\d{3}[\s\-]?\d{4}[\s\-]?\d{4}\b")

# Indian phone: +91/0 prefix optional, 10 digits starting with 6-9
_PHONE_RE = re.compile(
    r"(?<!\d)"  # no digit before
    r"(?:\+91[\s\-]?|0)?[6-9]\d{9}"  # optional country/trunk code + 10 digits
    r"(?!\d)"  # no digit after
)

# Email address
_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")

# OTP: 4–8 consecutive digits preceded by contextual keywords
_OTP_RE = re.compile(
    r"(?i)(\b(?:otp|one[\s\-]?time[\s\-]?password|passcode|verification[\s\-]?code)"
    r"[\s:is]*)\b\d{4,8}\b"
)

# Bank account number: 9–18 digits, preceded by account-related keywords
# (e.g. "account number:", "acc no", "a/c", "account#")
_ACCOUNT_RE = re.compile(
    r"(?i)(\b(?:a/c|acc(?:ount)?)(?:[\s\-]?(?:no|num|number)\.?)?[\s:#\-]*)\d{9,18}\b"
)

# Standalone long numeric strings that look like account/card numbers (16-18 digits)
_NUMERIC_ACCOUNT_RE = re.compile(r"\b\d{16,18}\b")


# Order matters: phone runs before Aadhaar so "+91XXXXXXXXXX" (12 digits) is not
# mis-detected as an Aadhaar number.
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("pan", _PAN_RE, "[PAN-REDACTED]"),
    ("phone", _PHONE_RE, "[PHONE-REDACTED]"),
    ("aadhaar", _AADHAAR_RE, "[AADHAAR-REDACTED]"),
    ("email", _EMAIL_RE, "[EMAIL-REDACTED]"),
    ("otp", _OTP_RE, r"\1[OTP-REDACTED]"),  # keeps keyword, redacts digits
    ("account_number", _ACCOUNT_RE, r"\1[ACCOUNT-REDACTED]"),
    ("account_number", _NUMERIC_ACCOUNT_RE, "[ACCOUNT-REDACTED]"),
]


# ── Result type ───────────────────────────────────────────────────────────────


class RedactionResult(NamedTuple):
    text: str  # The redacted text
    flags: list[str]  # Which PII types were found
    redaction_count: int  # Total number of redactions applied


# ── Redactor class ────────────────────────────────────────────────────────────


class PIIRedactor:
    """
    Stateless PII redactor. Create once and reuse across the application.

    Thread-safe: compiled regexes are shared state but never mutated.
    """

    def redact(self, text: str) -> RedactionResult:
        """
        Scan *text* for PII patterns and replace each match with a placeholder.

        Returns a :class:`RedactionResult` with the cleaned text, a list of
        detected PII type names, and the total count of substitutions.

        Does NOT raise on empty input — returns the input unchanged.
        """
        if not text or not text.strip():
            return RedactionResult(text=text, flags=[], redaction_count=0)

        result = text
        flags: list[str] = []
        total_count = 0

        for pii_type, pattern, replacement in _PATTERNS:
            # Count matches before substitution
            matches = pattern.findall(result)
            if matches:
                # Use subn for count
                result, n = pattern.subn(replacement, result)
                if n > 0:
                    if pii_type not in flags:
                        flags.append(pii_type)
                    total_count += n

        return RedactionResult(text=result, flags=flags, redaction_count=total_count)

    def contains_pii(self, text: str) -> bool:
        """Return True if any PII pattern is found in *text*."""
        if not text:
            return False
        return any(pattern.search(text) for _, pattern, _ in _PATTERNS)

    def scan_flags(self, text: str) -> list[str]:
        """Return the list of PII type names found in *text* without redacting."""
        if not text:
            return []
        found: list[str] = []
        for pii_type, pattern, _ in _PATTERNS:
            if pattern.search(text) and pii_type not in found:
                found.append(pii_type)
        return found


# ── Module-level singleton ────────────────────────────────────────────────────

#: Shared singleton — import and use this directly:
#:     from src.core.pii import pii_redactor
pii_redactor = PIIRedactor()
