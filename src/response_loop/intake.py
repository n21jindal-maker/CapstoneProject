"""
intake.py — the entry point of the response loop: PII filter and entry checks (plan task 3.1).

    accepted = await QuestionIntake().accept(session, raw_text)   # raises IntakeRejected
    accepted.question_id, accepted.text      # the redacted question: all anyone downstream ever sees

This is the **first** step. Nothing else (no agent, no model, no log line) sees the raw text:

1. **Entry checks, before any work** (edge-cases 3.2 and 3.3, arch §6.3). An empty or whitespace-only
   question is rejected; so is one over 2,000 characters, with a "please shorten" message. The length is
   checked on the raw input *before* any pattern runs, so a pasted megabyte cannot make the redactor
   spend time. Nothing is stored for a rejected question and no model is called.
2. **Normalise, then redact.** Questions are folded to NFKC and stripped of zero-width and control
   characters before the patterns run, so full-width digits or a zero-width space inside a PAN do not
   slip through (edge-case 3.1). The shared redactor (``src/core/pii.py``, the same one the review
   pipeline uses) then replaces each span with a placeholder. PII that is spelled out, split across
   sentences or deliberately misspelt is not caught here by design: the inbound Compliance Agent is the
   second net (tasks 3.4 and 3.18) and the Reviewer the third.
3. **A question with nothing left to answer is rejected.** If only placeholders remain (the user pasted
   just a phone number), there is no question to route and no reason to spend model calls on it.
4. **Persist before dispatch** (arch §6.3). The redacted question and its ``pii_redaction_count`` are
   committed before the question is handed on, so a crash later neither loses it nor leaks it.

Counts only in logs and in the database: how many spans, and of which types, never what they were. A
rejection carries a code and a fixed user-facing message, never the input.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import Question
from src.core.logging import get_logger
from src.core.pii import PIIRedactor, pii_redactor

log = get_logger(__name__)

MAX_QUESTION_CHARS = 2000

#: Fixed messages for the person asking. They never echo the input.
MESSAGES: dict[str, str] = {
    "empty": "Please type a question.",
    "too_long": (
        f"Your question is longer than {MAX_QUESTION_CHARS:,} characters. "
        "Please shorten it and send it again."
    ),
    "no_content": (
        "Your message only contained personal details, which are removed for your privacy. "
        "Please ask your question without them."
    ),
    "invalid": "Please type your question as text.",
    "pii_residual": (
        "We could not safely remove the personal details from your message. "
        "Please ask your question without them."
    ),
}

#: Characters with no visible width that can hide a digit run from a pattern.
_INVISIBLE = {
    cp: None for cp in (*range(0x200B, 0x2010), *range(0x2060, 0x2065), 0xFEFF, 0x00AD, 0x180E)
}
_PLACEHOLDER = re.compile(r"\[[A-Z]+-REDACTED\]")
_SPACES = re.compile(r"\s+")
_MAX_REDACTION_PASSES = 3


class IntakeRejected(Exception):  # noqa: N818 - a rejection, not an error
    """The question was not accepted. ``code`` keys ``MESSAGES``; the input is never in here."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    @property
    def message(self) -> str:
        return MESSAGES[self.code]


@dataclass(frozen=True)
class AcceptedQuestion:
    """What the rest of the response loop receives. Only the redacted text exists."""

    question_id: str
    text: str
    pii_redaction_count: int
    pii_types: tuple[str, ...] = field(default_factory=tuple)

    def summary(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "pii_redaction_count": self.pii_redaction_count,
            "pii_types": list(self.pii_types),
            "characters": len(self.text),
        }


def normalise(text: str) -> str:
    """
    Fold look-alike and invisible characters so the patterns see what a reader sees: NFKC (full-width
    digits become ASCII), no zero-width or soft-hyphen characters, no control characters, one space
    between words.
    """
    text = unicodedata.normalize("NFKC", text).translate(_INVISIBLE)
    text = "".join(
        ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cs", "Co")
    )
    return _SPACES.sub(" ", text).strip()


def _has_content(text: str) -> bool:
    """True if anything other than placeholders and punctuation is left."""
    return any(ch.isalnum() for ch in _PLACEHOLDER.sub(" ", text))


class QuestionIntake:
    def __init__(self, redactor: PIIRedactor | None = None) -> None:
        self._redactor = redactor or pii_redactor

    def check_and_redact(self, raw: object) -> tuple[str, int, tuple[str, ...]]:
        """
        The pure part: ``(redacted text, spans redacted, PII types)``, or ``IntakeRejected``. Does not
        touch the database. The length check runs before any pattern.
        """
        if not isinstance(raw, str):
            raise IntakeRejected("invalid")
        stripped = raw.strip()
        if not stripped:
            raise IntakeRejected("empty")
        if len(stripped) > MAX_QUESTION_CHARS:  # before any regex: the cap bounds the work
            raise IntakeRejected("too_long")

        text = normalise(stripped)
        if not text:  # only zero-width or control characters
            raise IntakeRejected("empty")
        if (
            len(text) > MAX_QUESTION_CHARS
        ):  # NFKC can expand (ligatures): the cap is on what we keep
            raise IntakeRejected("too_long")

        total, types = 0, []
        for _ in range(
            _MAX_REDACTION_PASSES
        ):  # a second pass catches a match a placeholder exposed
            result = self._redactor.redact(text)
            text = result.text
            total += result.redaction_count
            types += [t for t in result.flags if t not in types]
            if not result.redaction_count:
                break
        if self._redactor.contains_pii(
            text
        ):  # never persist something the filter itself still sees
            raise IntakeRejected("pii_residual")
        if not _has_content(text):
            raise IntakeRejected("no_content")
        return text, total, tuple(types)

    async def accept(self, session: AsyncSession, raw: object) -> AcceptedQuestion:
        """
        Run the entry checks, redact, and commit the redacted question **before** returning it for
        dispatch. Raises ``IntakeRejected``; a rejected question leaves nothing behind.
        """
        try:
            text, count, types = self.check_and_redact(raw)
        except IntakeRejected as rejected:
            length = len(raw) if isinstance(raw, str) else None
            log.info(
                "question_rejected", category="response", code=rejected.code, characters=length
            )
            raise

        question = Question(text_redacted=text, pii_redaction_count=count, status="pending")
        session.add(question)
        await session.flush()
        question_id = (
            question.question_id
        )  # read before the commit: an expiring session cannot lazy-load
        await session.commit()  # persisted before any agent runs (arch §6.3)
        accepted = AcceptedQuestion(question_id, text, count, types)
        log.info("question_accepted", category="response", **accepted.summary())
        return accepted
