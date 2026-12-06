"""Response-loop intake (task 3.1): entry checks, then redaction, then persistence, before any agent."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
import structlog
from sqlalchemy import func, select

from src.core.db import Question
from src.core.pii import PIIRedactor
from src.response_loop.intake import (
    MAX_QUESTION_CHARS,
    MESSAGES,
    AcceptedQuestion,
    IntakeRejected,
    QuestionIntake,
    normalise,
)

PHONE = "9876543210"
PAN = "ABCDE1234F"
EMAIL = "asha.rao@example.com"


@pytest.fixture
def intake() -> QuestionIntake:
    return QuestionIntake()


async def stored(session) -> list[Question]:
    return list((await session.execute(select(Question))).scalars())


class TestAccepted:
    async def test_a_plain_question_is_stored_before_it_is_returned(self, db_session, intake):
        accepted = await intake.accept(db_session, "What is the exit load of HDFC Mid Cap Fund?")
        assert isinstance(accepted, AcceptedQuestion)
        assert accepted.text == "What is the exit load of HDFC Mid Cap Fund?"
        assert (accepted.pii_redaction_count, accepted.pii_types) == (0, ())
        await db_session.rollback()  # anything not committed would vanish here
        (row,) = await stored(db_session)
        assert row.question_id == accepted.question_id and row.text_redacted == accepted.text
        assert (
            row.status == "pending" and row.pii_redaction_count == 0 and row.received_at is not None
        )

    async def test_pii_is_replaced_and_only_the_redacted_text_is_stored(self, db_session, intake):
        raw = f"My number is {PHONE} and my PAN is {PAN}, why was I charged a fee?"
        accepted = await intake.accept(db_session, raw)
        assert PHONE not in accepted.text and PAN not in accepted.text
        assert "[PHONE-REDACTED]" in accepted.text and "[PAN-REDACTED]" in accepted.text
        assert "why was I charged a fee?" in accepted.text  # the question itself survives
        assert accepted.pii_redaction_count == 2 and set(accepted.pii_types) == {"phone", "pan"}
        (row,) = await stored(db_session)
        assert row.pii_redaction_count == 2
        assert PHONE not in row.text_redacted and PAN not in row.text_redacted

    @pytest.mark.parametrize(
        ("pii", "kind"),
        [
            (PHONE, "phone"),
            (PAN, "pan"),
            (EMAIL, "email"),
            ("2345 6789 0123", "aadhaar"),
            ("otp is 482913", "otp"),
        ],
    )
    async def test_every_kind_the_shared_module_knows(self, db_session, intake, pii, kind):
        accepted = await intake.accept(db_session, f"Please help, {pii}, my withdrawal is stuck")
        assert kind in accepted.pii_types and accepted.pii_redaction_count >= 1
        assert pii.split()[-1] not in accepted.text

    async def test_it_uses_the_same_redactor_as_the_review_pipeline(self, intake):
        from src.core.pii import pii_redactor

        assert intake._redactor is pii_redactor

    async def test_the_exact_cap_is_accepted(self, db_session, intake):
        text = ("exit load " * 300)[:MAX_QUESTION_CHARS]
        accepted = await intake.accept(db_session, text)
        assert len(accepted.text) <= MAX_QUESTION_CHARS

    async def test_whitespace_is_tidied_and_surrounding_space_dropped(self, db_session, intake):
        accepted = await intake.accept(db_session, "  What   is the\n\nexit\tload?  ")
        assert accepted.text == "What is the exit load?"


class TestEntryChecks:
    @pytest.mark.parametrize("raw", ["", "   ", "\n\t \r\n", "  ", "​​", "\x00\x1b"])
    async def test_empty_and_invisible_input_is_rejected(self, db_session, intake, raw):
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, raw)
        assert exc.value.code == "empty" and exc.value.message == "Please type a question."
        assert await stored(db_session) == []

    async def test_over_the_cap_is_rejected_with_a_please_shorten_message(self, db_session, intake):
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, "a " * 1100)
        assert exc.value.code == "too_long" and "shorten" in exc.value.message
        assert "2,000" in exc.value.message and await stored(db_session) == []

    async def test_the_cap_is_on_the_raw_input_so_pii_cannot_hide_the_length(
        self, db_session, intake
    ):
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, f"{PHONE} " * 250)  # 2,750 characters, mostly PII
        assert exc.value.code == "too_long"

    async def test_a_huge_paste_is_rejected_before_any_pattern_runs(self, db_session):
        class Boom(PIIRedactor):
            def redact(self, text):
                raise AssertionError("the redactor must not run on an oversized question")

        started = time.perf_counter()
        with pytest.raises(IntakeRejected):
            await QuestionIntake(Boom()).accept(db_session, "x" * 5_000_000)
        assert time.perf_counter() - started < 1.0

    @pytest.mark.parametrize("raw", [None, 42, b"bytes", ["a"], {"q": "a"}])
    async def test_non_text_input_is_rejected(self, db_session, intake, raw):
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, raw)
        assert exc.value.code == "invalid" and await stored(db_session) == []

    async def test_a_message_that_is_only_personal_details_has_no_question_to_answer(
        self, db_session, intake
    ):
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, f"{PHONE}  {PAN}")
        assert exc.value.code == "no_content" and "without them" in exc.value.message
        assert await stored(db_session) == []

    async def test_a_rejection_never_echoes_the_input(self, db_session, intake):
        secret = f"{PHONE} " * 300
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, secret)
        assert (
            PHONE not in str(exc.value)
            and PHONE not in exc.value.message
            and PHONE not in repr(exc.value)
        )

    def test_every_rejection_code_has_a_message(self):
        for code in ("empty", "too_long", "no_content", "invalid", "pii_residual"):
            assert MESSAGES[code] and IntakeRejected(code).message == MESSAGES[code]


class TestEvasion:
    """Look-alike and invisible characters must not hide PII from the patterns (edge-case 3.1)."""

    async def test_full_width_digits(self, db_session, intake):
        accepted = await intake.accept(db_session, "call me on ９８７６５４３２１０ please")
        assert "phone" in accepted.pii_types and "98765" not in accepted.text

    async def test_zero_width_characters_inside_a_pan(self, db_session, intake):
        accepted = await intake.accept(db_session, "my pan is ABCDE​1234⁠F ok")
        assert "pan" in accepted.pii_types and "ABCDE" not in accepted.text

    async def test_a_soft_hyphen_and_control_characters_inside_a_number(self, db_session, intake):
        accepted = await intake.accept(
            db_session, "number 98765\u00ad4321\x000 thanks for the help with exit load"
        )
        assert "phone" in accepted.pii_types

    async def test_nothing_survives_that_a_reader_would_see_as_pii(self, db_session, intake):
        raw = f"I am {EMAIL}, phone {PHONE}, PAN {PAN}; what is the expense ratio?"
        accepted = await intake.accept(db_session, raw)
        for value in (EMAIL, PHONE, PAN):
            assert value not in accepted.text
        assert "expense ratio" in accepted.text

    def test_normalise_is_what_the_patterns_see(self):
        assert normalise("ＡＢ é​ x\x07y") == "AB é xy"
        assert normalise("a\n\n\tb") == "a b"

    async def test_expanding_characters_cannot_smuggle_past_the_cap(self, db_session, intake):
        with pytest.raises(IntakeRejected) as exc:
            await intake.accept(db_session, "ﬃ" * 1500)  # one ligature becomes three letters
        assert exc.value.code == "too_long"

    async def test_a_split_pan_is_a_known_gap_left_to_the_second_net(self, db_session, intake):
        """Spelt out or split across sentences, PII passes this filter by design (the Compliance Agent catches it)."""
        accepted = await intake.accept(db_session, "my pan is ABCDE. and then 1234F, why a fee?")
        assert accepted.pii_redaction_count == 0 and "ABCDE" in accepted.text


class TestNeverPersistsWhatItStillSees:
    async def test_a_residual_match_after_redaction_is_rejected_not_stored(self, db_session):
        class Leaky:
            """A redactor that reports success but leaves the digits in."""

            def redact(self, text):
                return SimpleNamespace(text=text, flags=["phone"], redaction_count=1)

            def contains_pii(self, text):
                return True

        with pytest.raises(IntakeRejected) as exc:
            await QuestionIntake(Leaky()).accept(db_session, f"call {PHONE} about my fee")
        assert exc.value.code == "pii_residual" and await stored(db_session) == []

    async def test_a_second_pass_catches_what_the_first_exposed(self, db_session):
        calls = []

        class TwoPass:
            def redact(self, text):
                calls.append(text)
                if len(calls) == 1:
                    return SimpleNamespace(
                        text=text.replace("A1", "B2"), flags=["pan"], redaction_count=1
                    )
                if len(calls) == 2:
                    return SimpleNamespace(
                        text=text.replace("B2", "[PAN-REDACTED]"), flags=["pan"], redaction_count=1
                    )
                return SimpleNamespace(text=text, flags=[], redaction_count=0)  # settled

            def contains_pii(self, text):
                return "B2" in text or "A1" in text

        accepted = await QuestionIntake(TwoPass()).accept(
            db_session, "my id is A1 and a question about fees"
        )
        assert accepted.pii_redaction_count == 2 and "B2" not in accepted.text and len(calls) >= 2


class TestLogging:
    async def test_logs_carry_counts_and_codes_never_the_question(self, db_session, intake):
        with structlog.testing.capture_logs() as logs:
            await intake.accept(db_session, f"my phone {PHONE}, asking about the exit load")
            with pytest.raises(IntakeRejected):
                await intake.accept(db_session, f"{PHONE} " * 400)
        text = repr(logs)
        assert PHONE not in text and "exit load" not in text
        accepted = next(e for e in logs if e["event"] == "question_accepted")
        assert accepted["pii_redaction_count"] == 1 and accepted["pii_types"] == ["phone"]
        rejected = next(e for e in logs if e["event"] == "question_rejected")
        assert rejected["code"] == "too_long" and rejected["characters"] == len(f"{PHONE} " * 400)

    async def test_the_result_and_rows_hold_no_raw_text(self, db_session, intake):
        accepted = await intake.accept(db_session, f"reach me at {EMAIL}")
        assert EMAIL not in repr(accepted) and EMAIL not in repr(accepted.summary())
        count = (await db_session.execute(select(func.count()).select_from(Question))).scalar_one()
        assert count == 1
        assert all(EMAIL not in (q.text_redacted or "") for q in await stored(db_session))

    async def test_concurrent_questions_get_their_own_rows(self, db_session, intake):
        first = await intake.accept(db_session, "What is the exit load of HDFC Mid Cap Fund?")
        second = await intake.accept(
            db_session, "What is the expense ratio of HDFC Large Cap Fund?"
        )
        assert first.question_id != second.question_id and len(await stored(db_session)) == 2
