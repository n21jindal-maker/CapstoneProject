"""
test_logging.py — Unit tests for the PII-safe structured logging module.
"""

from __future__ import annotations


class TestLogging:
    def test_get_logger_returns_logger(self) -> None:
        from src.core.logging import get_logger

        log = get_logger("test.module")
        assert log is not None

    def test_configure_logging_does_not_crash(self) -> None:
        from src.core.logging import configure_logging

        configure_logging("DEBUG")  # should not raise

    def test_hash_sensitive_input(self) -> None:
        from src.core.logging import _hash_sensitive_input

        h = _hash_sensitive_input("some sensitive text")
        assert isinstance(h, str)
        assert len(h) == 16  # 16 hex chars
        # Same input → same hash
        assert _hash_sensitive_input("some sensitive text") == h
        # Different input → different hash
        assert _hash_sensitive_input("different text") != h

    def test_pii_in_log_values_is_redacted(self) -> None:
        """The PII sanitise processor should catch PII in log event dicts."""
        from src.core.logging import _pii_sanitise_processor

        event_dict = {
            "event": "user_message",
            "text": "My PAN is ABCDE1234F",
        }
        result = _pii_sanitise_processor(None, "info", event_dict)
        assert "[PAN-REDACTED]" in result["text"]
        assert "ABCDE1234F" not in result["text"]
        assert "_pii_redacted_keys" in result
        assert "text" in result["_pii_redacted_keys"]

    def test_clean_log_values_pass_through(self) -> None:
        from src.core.logging import _pii_sanitise_processor

        event_dict = {
            "event": "ingestion_complete",
            "sources_fetched": "5",
            "scheme_id": "hdfc-large-cap",
        }
        result = _pii_sanitise_processor(None, "info", event_dict)
        assert result["scheme_id"] == "hdfc-large-cap"
        assert "_pii_redacted_keys" not in result
