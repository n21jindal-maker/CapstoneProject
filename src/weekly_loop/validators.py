"""
validators.py — the full validator list for the pulse and the fee explainer (plan task 2.9, arch §6.2).

    report = Validators().validate(draft, window_reviews, explainer)
    if report.blocked:           # any violation blocks publish
        ...                      # report.violations says what failed, one record each

The generators (2.7, 2.8) run light checks while they write; this is the independent check on the
finished output, run on what will actually be published, and it trusts nothing the generators claim.
Every check recomputes from the draft's text and the stored data (the word count from the text, the
quotes against the stored reviews, the explainer's sources and date against the corpus).

A ``Violation`` is ``(output, code, detail)``. The detail names counts, ranks and identifiers only,
never review or explainer text, so a record can be logged and stored safely. The orchestrator (2.12)
stores the violations with the run and sets the pulse status to ``blocked``.

Pulse: at most 250 words; 1 to 3 themes, each with a label, a count, the window and at least one review
ID from the window, and each shown in the text; a quote for every theme that has an eligible review
(fewer only when the draft says a theme has none), each a verbatim substring of a review in the window
that belongs to its theme; exactly 3 action ideas, each naming a reported theme; every support signal
with a valid cluster key, a count and a window; window dates present and in the text; no PII; no
advice or return figure (arch §9.1: a ``%`` is allowed only in a sentence with a fee term).

Explainer: 1 to 6 bullets; exactly 2 distinct source links, both allowlisted and both a ``source_url``
of the corpus; each cited by a chunk that exists; last-checked date = earliest ``fetched_on`` of the
cited chunks; ``fee_topic`` in the taxonomy; every figure in a bullet present in the cited chunks;
no PII; no advice or return figure.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from src.core.compliance_patterns import ComplianceScanner, compliance_scanner
from src.core.db import Review
from src.core.logging import get_logger
from src.core.pii import PIIRedactor, pii_redactor
from src.core.registry import SourceRegistry
from src.core.taxonomy import Taxonomy, taxonomy
from src.core.vector_store import VectorStore, vector_store
from src.weekly_loop.fee_explainer import FeeExplainer
from src.weekly_loop.pulse_generator import (
    MAX_WORDS,
    N_ACTIONS,
    QUIET_NO_REVIEWS,
    QUIET_NO_THEMES,
    PulseDraft,
    _fmt,
    count_words,
)
from src.weekly_loop.trends import BASELINE_NOTE, trend_phrase

log = get_logger(__name__)

MAX_THEMES = 3
MAX_BULLETS = 6
N_SOURCES = 2

Output = Literal["pulse", "explainer"]
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUMBER.findall(text)}


@dataclass(frozen=True)
class Violation:
    output: Output
    code: str
    detail: str = ""  # counts, ranks and identifiers only: never review or explainer text

    def __str__(self) -> str:
        return f"{self.output}:{self.code}" + (f" ({self.detail})" if self.detail else "")


@dataclass(frozen=True)
class ValidationReport:
    violations: tuple[Violation, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.violations

    @property
    def blocked(self) -> bool:
        """Any violation blocks publishing."""
        return bool(self.violations)

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(f"{v.output}:{v.code}" for v in self.violations)

    def summary(self) -> dict[str, object]:
        return {"ok": self.ok, "violations": [str(v) for v in self.violations]}


class Validators:
    def __init__(
        self,
        *,
        store: VectorStore | None = None,
        registry: SourceRegistry | None = None,
        tax: Taxonomy | None = None,
        scanner: ComplianceScanner | None = None,
        redactor: PIIRedactor | None = None,
    ) -> None:
        self._store = store or vector_store
        self._registry = registry or SourceRegistry()
        self._tax = tax or taxonomy
        self._scanner = scanner or compliance_scanner
        self._redactor = redactor or pii_redactor

    # ── Shared text checks ─────────────────────────────────────────────────────

    def _text_checks(self, output: Output, text: str, out: list[Violation]) -> None:
        flags = self._redactor.scan_flags(text)
        if flags:
            out.append(Violation(output, "pii_found", ",".join(flags)))
        returns = self._scanner.scan_returns(text)
        if returns:
            out.append(Violation(output, "returns_figure", f"{len(returns)} hit(s)"))
        advice = self._scanner.scan_advice(text, "outbound")
        if advice:
            out.append(Violation(output, "advice_language", f"{len(advice)} hit(s)"))

    # ── Pulse ──────────────────────────────────────────────────────────────────

    def validate_pulse(self, draft: PulseDraft, reviews: Sequence[Review]) -> list[Violation]:
        v: list[Violation] = []
        add = lambda code, detail="": v.append(Violation("pulse", code, detail))  # noqa: E731
        by_id = {r.synthetic_review_id: r for r in reviews}
        text = draft.text

        words = count_words(text)
        if words > MAX_WORDS:
            add("too_long", f"{words} words, cap {MAX_WORDS}")

        if not (draft.window_start and draft.window_end) or draft.window_start >= draft.window_end:
            add("window_missing", "start and end must both be set, start before end")
        else:
            for stamp in (draft.window_start, draft.window_end):
                if _fmt(stamp) not in text:
                    add("window_not_in_text", stamp.isoformat())

        if draft.quiet:
            self._check_quiet(draft, reviews, add)
        else:
            self._check_themes(draft, by_id, add)
            self._check_quotes(draft, by_id, add)
            self._check_actions(draft, add)
        self._check_signals(draft, add)
        self._check_trends(draft, add)
        # The review IDs the pulse cites are system-generated random UUIDs, and about 1 in 250 ends in
        # twelve digits, which the Aadhaar pattern would read as a national ID and block a clean pulse.
        # Only those exact IDs are set aside; everything else, quotes included, is scanned.
        scanned = text
        for q in draft.quotes:
            scanned = scanned.replace(q.synthetic_review_id, "[review-id]")
        self._text_checks("pulse", scanned, v)
        return v

    def _check_themes(self, draft: PulseDraft, by_id: dict[str, Review], add) -> None:
        themes = draft.themes
        if not 1 <= len(themes) <= MAX_THEMES:
            add("theme_count", f"{len(themes)} themes, need 1 to {MAX_THEMES}")
        seen: set[str] = set()
        for t in themes:
            where = f"rank {t.rank}, {t.theme_id}"
            if t.theme_id in seen:
                add("theme_duplicate", where)
            seen.add(t.theme_id)
            if t.theme_id not in self._tax.reportable_themes:
                add("theme_not_reportable", where)
            if not t.label or t.count < 1:
                add("theme_incomplete", where)
            if not t.review_ids:
                add("theme_without_review_ids", where)
            elif not set(t.review_ids) <= by_id.keys():
                add("theme_review_not_in_window", where)
            elif t.count != len(t.review_ids):
                add("theme_count_mismatch", f"{where}: {t.count} vs {len(t.review_ids)} IDs")
            if t.label and f"{t.label}: {t.count} reviews" not in draft.text:
                add("theme_not_in_text", where)

    def _check_quotes(self, draft: PulseDraft, by_id: dict[str, Review], add) -> None:
        reported = {t.theme_id: t for t in draft.themes}
        quoted: set[str] = set()
        for q in draft.quotes:
            where = f"{q.theme_id}, {q.synthetic_review_id}"
            theme = reported.get(q.theme_id)
            if theme is None:
                add("quote_theme_not_reported", where)
            elif q.synthetic_review_id not in theme.review_ids:
                add("quote_review_not_in_theme", where)
            if q.theme_id in quoted:
                add("quote_duplicate_theme", where)
            quoted.add(q.theme_id)
            review = by_id.get(q.synthetic_review_id)
            if review is None:
                add("quote_review_not_in_window", where)
            elif not q.text or q.text not in review.text_redacted:
                add("quote_not_verbatim", where)
            if f"“{q.text}”" not in draft.text or q.synthetic_review_id not in draft.text:
                add("quote_not_in_text", where)
        missing = [
            t.theme_id
            for t in draft.themes
            if t.theme_id not in quoted and t.theme_id not in draft.themes_without_quote
        ]
        if missing:
            add("quote_missing", ", ".join(missing))
        if len(draft.quotes) > MAX_THEMES:
            add("quote_count", f"{len(draft.quotes)} quotes")

    def _check_actions(self, draft: PulseDraft, add) -> None:
        if len(draft.actions) != N_ACTIONS:
            add("action_count", f"{len(draft.actions)} ideas, need {N_ACTIONS}")
        labels = {t.theme_id: t.label for t in draft.themes}
        for i, a in enumerate(draft.actions, 1):
            label = labels.get(a.theme_id)
            if label is None:
                add("action_theme_not_reported", f"idea {i}, {a.theme_id}")
            elif label.lower() not in a.text.lower():
                add("action_theme_not_named", f"idea {i}, {a.theme_id}")
            if a.text not in draft.text:
                add("action_not_in_text", f"idea {i}")

    @staticmethod
    def _check_quiet(draft: PulseDraft, reviews: Sequence[Review], add) -> None:
        """
        A quiet pulse (task 2.16) reports nothing it cannot back: no themes, quotes or ideas, no trend,
        and a review count that matches both the claimed reviews and the reason it gives.
        """
        if draft.quiet not in ("no_reviews", "no_themes"):
            add("quiet_reason_unknown", draft.quiet)
        if draft.themes or draft.quotes or draft.actions:
            add("quiet_has_content", "a quiet pulse carries no themes, quotes or action ideas")
        if draft.trends is not None:
            add("quiet_has_trend")
        if draft.review_count != len(reviews):
            add(
                "quiet_count_mismatch", f"{draft.review_count} stated, {len(reviews)} in the window"
            )
        if draft.quiet == "no_reviews":
            if reviews:
                add("quiet_not_empty", f"{len(reviews)} reviews in the window")
            if QUIET_NO_REVIEWS not in draft.text:
                add("quiet_phrase_missing", "no_reviews")
        elif draft.quiet == "no_themes":
            if not reviews:
                add("quiet_empty_but_themes_claimed")
            if QUIET_NO_THEMES not in draft.text:
                add("quiet_phrase_missing", "no_themes")

    def _check_signals(self, draft: PulseDraft, add) -> None:
        for i, s in enumerate(draft.support_signals, 1):
            if not s.cluster_key or not self._tax.is_valid_cluster_key(s.cluster_key):
                add("signal_cluster_key", f"signal {i}")
            if s.count < 1:
                add("signal_count", f"signal {i}")
            if not (s.window_start and s.window_end) or s.window_start >= s.window_end:
                add("signal_window", f"signal {i}")

    def _check_trends(self, draft: PulseDraft, add) -> None:
        """The week-on-week wording in the text must come from the stored comparison, and vice versa."""
        trends = draft.trends
        compared = trends is not None and trends.status == "compared"
        says_compared = "vs last pulse" in draft.text or "since last pulse" in draft.text
        if says_compared and not compared:
            add("trend_unsupported", "the text compares weeks but no comparison is recorded")
        if trends is None:
            return
        reported = {t.theme_id for t in draft.themes}
        if any(t.theme_id not in reported for t in trends.themes):
            add("trend_theme_not_reported")
        if compared and "trend" not in draft.left_out:
            by_theme = trends.by_theme()
            for t in draft.themes:
                phrase = trend_phrase(by_theme.get(t.theme_id))
                if phrase and f", {phrase}" not in draft.text:
                    add("trend_not_in_text", f"rank {t.rank}, {t.theme_id}")
        if (
            trends.baseline
            and "baseline_note" not in draft.left_out
            and BASELINE_NOTE not in draft.text
        ):
            add("baseline_note_missing")

    # ── Explainer ──────────────────────────────────────────────────────────────

    def validate_explainer(self, explainer: FeeExplainer) -> list[Violation]:
        v: list[Violation] = []
        add = lambda code, detail="": v.append(Violation("explainer", code, detail))  # noqa: E731

        if not 1 <= len(explainer.bullets) <= MAX_BULLETS:
            add("bullet_count", f"{len(explainer.bullets)} bullets, need 1 to {MAX_BULLETS}")
        if any(not b.strip() for b in explainer.bullets):
            add("bullet_empty")
        if explainer.fee_topic not in self._tax.fee_topics:
            add("fee_topic_unknown", explainer.fee_topic)

        sources = explainer.sources
        if len(sources) != N_SOURCES or len(set(sources)) != N_SOURCES:
            add("source_count", f"{len(set(sources))} distinct of {len(sources)}")
        self._registry.reload_if_changed()
        for url in sources:
            if not self._registry.is_citation_allowed(url):
                add("source_not_allowlisted", url)

        found = self._store.collection.get(
            ids=list(dict.fromkeys(explainer.chunk_ids)), include=["documents", "metadatas"]
        )
        chunks = list(zip(found["documents"] or [], found["metadatas"] or [], strict=True))
        if len(chunks) != len(set(explainer.chunk_ids)) or not chunks:
            add("chunk_not_in_corpus", f"{len(chunks)} of {len(explainer.chunk_ids)} found")
        else:
            for url in sources:
                if self._store.collection.get(where={"source_url": url}, limit=1)["ids"] == []:
                    add("source_not_in_corpus", url)
            cited = {m["source_url"] for _, m in chunks}
            if cited != set(sources):
                add("source_not_cited_by_chunk", f"{len(cited)} cited, {len(set(sources))} listed")
            earliest = min(date.fromisoformat(m["fetched_on"]) for _, m in chunks)
            if explainer.last_checked != earliest:
                add("last_checked_wrong", f"{explainer.last_checked} vs earliest {earliest}")
            available = _numbers(" ".join(d for d, _ in chunks))
            for i, b in enumerate(explainer.bullets, 1):
                if not _numbers(b) <= available:
                    add("bullet_figure_not_in_chunks", f"bullet {i}")

        self._text_checks("explainer", " ".join(explainer.bullets), v)
        return v

    # ── Both ───────────────────────────────────────────────────────────────────

    def validate(
        self,
        draft: PulseDraft,
        reviews: Sequence[Review],
        explainer: FeeExplainer | None = None,
    ) -> ValidationReport:
        """The pulse and, when there is one, the explainer. Any violation blocks publishing."""
        violations = self.validate_pulse(draft, reviews)
        if explainer is not None:
            violations += self.validate_explainer(explainer)
        report = ValidationReport(tuple(violations))
        log.info(
            "validation",
            category="weekly",
            ok=report.ok,
            violations=len(violations),
            codes=sorted({str(v).split(" ")[0] for v in violations}),
        )
        return report
