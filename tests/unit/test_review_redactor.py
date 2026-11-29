"""Review PII redactor (task 2.2): in-place redaction, synthetic IDs, counts-only stats and logs."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime

from src.core.hashing import hashed_store_id
from src.core.pii import RedactionResult
from src.weekly_loop.review_fetcher import RawReview
from src.weekly_loop.review_redactor import (
    SYNTHETIC_PREFIX,
    RedactedReview,
    redact_reviews,
)

WHEN = datetime(2026, 12, 3, 5, 0, tzinfo=UTC)


def raw(text: str, rid: str = "gp:raw-1", rating: int = 2) -> RawReview:
    return RawReview(
        hashed_store_id=hashed_store_id(rid),
        rating=rating,
        review_date=date(2026, 12, 3),
        created_at=WHEN,
        content=text,
    )


def one(text: str) -> RedactedReview:
    out, _ = redact_reviews([raw(text)])
    assert len(out) == 1
    return out[0]


class TestRedactionInPlace:
    def test_the_complaint_survives_a_phone_number(self):
        r = one("My number is 9876543210, why was I charged an exit fee?")
        assert "9876543210" not in r.text_redacted
        assert "[PHONE-REDACTED]" in r.text_redacted
        assert "why was I charged an exit fee?" in r.text_redacted  # edge-case 2.3

    def test_every_pii_shape_is_removed(self):
        text = (
            "PAN ABCDE1234F, aadhaar 2345 6789 0123, mail a.b@example.com, "
            "otp 482913, account number 123456789012 - money stuck in my SIP"
        )
        r = one(text)
        for leaked in ("ABCDE1234F", "2345 6789 0123", "a.b@example.com", "482913", "123456789012"):
            assert leaked not in r.text_redacted
        assert "money stuck in my SIP" in r.text_redacted

    def test_clean_text_is_unchanged_apart_from_trimming(self):
        assert one("  Withdrawal took 5 days.  ").text_redacted == "Withdrawal took 5 days."

    def test_fund_and_ticket_numbers_are_not_over_redacted(self):
        text = "Ticket no 28820536 about HDFC Large Cap 0.98% on 20112026"
        assert one(text).text_redacted == text


class TestIdentity:
    def test_synthetic_id_is_rev_plus_a_uuid4_and_unique(self):
        out, _ = redact_reviews([raw("slow kyc", "a"), raw("slow kyc", "b")])
        ids = [r.synthetic_review_id for r in out]
        assert len(set(ids)) == 2
        for i in ids:
            assert i.startswith(SYNTHETIC_PREFIX)
            assert uuid.UUID(i.removeprefix(SYNTHETIC_PREFIX)).version == 4

    def test_the_hashed_store_id_is_carried_and_the_raw_id_is_absent(self):
        r = one("fees too high")
        assert r.hashed_store_id == hashed_store_id("gp:raw-1")
        assert "raw-1" not in repr(r) and "gp:" not in repr(r)

    def test_other_fields_pass_through_and_the_title_stays_empty(self):
        r = one("app crashes on login")
        assert (r.rating, r.review_date, r.created_at, r.title) == (
            2,
            date(2026, 12, 3),
            WHEN,
            None,
        )

    def test_only_the_expected_fields_exist(self):
        assert set(vars(one("ok app"))) == {
            "synthetic_review_id", "hashed_store_id", "rating", "text_redacted",
            "review_date", "created_at", "title",
        }  # fmt: skip

    def test_ids_are_injectable_for_tests(self):
        ids = iter(["rev-1", "rev-2"])
        out, _ = redact_reviews([raw("a b", "x"), raw("c d", "y")], id_factory=lambda: next(ids))
        assert [r.synthetic_review_id for r in out] == ["rev-1", "rev-2"]


class TestDrops:
    def test_a_review_with_nothing_left_but_placeholders_or_emoji_is_dropped_and_counted(self):
        out, stats = redact_reviews(
            [raw("9876543210"), raw("👍👍👍"), raw("!!!"), raw("real text")]
        )
        assert [r.text_redacted for r in out] == ["real text"]
        assert stats.dropped_no_text == 3 and stats.reviews_with_pii == 1

    def test_a_review_that_still_matches_after_redaction_is_dropped_not_stored(self):
        class Leaky:
            def redact(self, text):
                return RedactionResult(text=text, flags=[], redaction_count=0)

            def contains_pii(self, text):
                return "ABCDE1234F" in text

        out, stats = redact_reviews(
            [raw("my pan ABCDE1234F"), raw("fine review")],
            redactor=Leaky(),  # type: ignore[arg-type]
        )
        assert [r.text_redacted for r in out] == ["fine review"]
        assert stats.dropped_residual_pii == 1


class TestStatsAndLogs:
    def test_stats_count_reviews_redactions_and_types(self):
        out, stats = redact_reviews(
            [
                raw("call 9876543210 or 9123456780 about my SIP", "a"),
                raw("mail me x@y.com, SIP failed", "b"),
                raw("no pii here, SIP failed", "c"),
            ]
        )
        assert len(out) == 3
        assert (stats.reviews_in, stats.reviews_out, stats.reviews_with_pii) == (3, 3, 2)
        assert stats.redactions == 3
        assert stats.by_type == {"phone": 1, "email": 1}  # reviews affected per type

    def test_logs_and_summary_carry_counts_only(self, capsys, caplog):
        text = "my pan ABCDE1234F and number 9876543210, withdrawal stuck"
        _, stats = redact_reviews([raw(text, "gp:very-secret-id")])
        shown = capsys.readouterr().out + caplog.text + str(stats.summary())
        for leaked in ("ABCDE1234F", "9876543210", "withdrawal stuck", "very-secret-id"):
            assert leaked not in shown
        assert "reviews_redacted" in shown and re.search(r"redactions\D+2", shown)

    def test_empty_input(self):
        out, stats = redact_reviews([])
        assert out == [] and stats.reviews_in == 0
