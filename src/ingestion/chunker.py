"""
chunker.py — Turns a fetched page into corpus chunks (plan task 1.2).

Implements the plan's "Chunking Strategy":
  - one chunk per source per ``section_key`` (src/ingestion/sections.py); facts
    are 60–570 characters, so nothing is split by size unless a chunk passes
    ``max_chars``, and then only at item boundaries;
  - text is ``{scheme name} — {Label}: {value}. …``: the template adds labels
    and punctuation only, never claims (``LABEL_WORDS`` lists every word it may add);
  - values are formatted as the page shows them (``0.20%``, ``₹1,00,000``,
    ``29 Jul 2022``);
  - the expense ratio's daily as-of date is metadata (``as_of``), not text, so
    it never forces a re-embed;
  - every chunk passes the PII redactor before it can be embedded;
  - ``chunk_id`` = sha256(scheme_id|section_key|chunk_index)[:16] and
    ``content_hash`` = sha256(normalised text) (arch §5.3).

``chunk_source`` never raises for a per-source problem: it returns either a
``ChunkedSource`` or a ``ParseFailure`` (log code ``ingestion_parse_empty``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from src.core.clock import to_ist
from src.core.logging import get_logger
from src.core.pii import PIIRedactor
from src.core.registry import SchemeSource
from src.core.vector_store import Chunk
from src.ingestion.fetcher import FetchedPage
from src.ingestion.parser import (
    PARSE_EMPTY_CODE,
    HelpArticle,
    ParseEmpty,
    SchemeFacts,
    parse_help_article,
    parse_scheme_page,
)
from src.ingestion.sections import SECTION_KEYS

log = get_logger(__name__)

MAX_CHUNK_CHARS = 1500
_SEP = " — "

_LABELS = (
    "Fund house",
    "Category",
    "Plan",
    "Investment objective",
    "Expense ratio",
    "Exit load",
    "Minimum SIP amount",
    "Minimum first investment",
    "Minimum additional investment",
    "Lock-in period",
    "Riskometer",
    "Benchmark",
    "Fund manager",
    "Fund managers",
    "since",
    "Underlying fund",
    "Tax implication",
    "Stamp duty on investment",
)
_UNITS = ("year", "years", "month", "months", "day", "days")

#: Every word the templates may add; anything else in a chunk comes from the source.
LABEL_WORDS: frozenset[str] = frozenset(
    word.lower() for label in (*_LABELS, *_UNITS) for word in label.split()
)

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class ChunkedSource:
    scheme_id: str
    source_url: str
    chunks: tuple[Chunk, ...]
    missing_topics: tuple[str, ...]
    pii_redactions: int


@dataclass(frozen=True)
class ParseFailure:
    scheme_id: str
    source_url: str
    detail: str

    @property
    def code(self) -> str:
        return PARSE_EMPTY_CODE


ChunkResult = ChunkedSource | ParseFailure


@dataclass(frozen=True)
class _Section:
    key: str
    header: str  # scheme name or article title, repeated on every split part
    units: tuple[str, ...]  # "Label: value." sentences or article items
    source_fields: tuple[str, ...]
    as_of: date | None = None


# ── Formatting ─────────────────────────────────────────────────────────────────


def format_inr(amount: int) -> str:
    """Indian digit grouping: 100000 → '₹1,00,000'."""
    digits = str(amount)
    if len(digits) <= 3:
        return f"₹{digits}"
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return "₹" + ",".join([*groups, tail])


def format_lock_in(lock_in: tuple[int, int, int]) -> str:
    names = (("year", "years"), ("month", "months"), ("day", "days"))
    return " ".join(
        f"{n} {one if n == 1 else many}" for n, (one, many) in zip(lock_in, names, strict=True) if n
    )


def _date(value: date) -> str:
    return f"{value.day:02d} {_MONTHS[value.month - 1]} {value.year}"


def _sentence(label: str, value: str) -> str:
    value = value.strip()
    return f"{label}: {value}" if value.endswith((".", "!", "?")) else f"{label}: {value}."


def _category(facts: SchemeFacts) -> str | None:
    parts = [p for p in (facts.category, facts.sub_category) if p]
    return " – ".join(parts) or None


# ── Scheme page sections ───────────────────────────────────────────────────────


def _scheme_sections(facts: SchemeFacts) -> list[_Section]:
    name = facts.scheme_name
    category = _category(facts)
    builders: dict[str, Callable[[], _Section | None]] = {
        "overview": lambda: _section(
            "overview",
            name,
            [
                ("Fund house", facts.fund_house),
                ("Category", category),
                ("Plan", facts.plan),
                ("Investment objective", facts.objective),
            ],
            (
                "scheme_name",
                "fund_house",
                "category",
                "sub_category",
                "plan_type",
                "scheme_type",
                "description",
            ),
        ),
        "expense_ratio": lambda: _section(
            "expense_ratio",
            name,
            [("Expense ratio", f"{facts.expense_ratio:.2f}%" if facts.expense_ratio else None)],
            ("expense_ratio", "historic_fund_expense[0].as_on_date")
            if facts.expense_ratio_as_of
            else ("expense_ratio",),
            as_of=facts.expense_ratio_as_of,
        ),
        "exit_load": lambda: _section(
            "exit_load", name, [("Exit load", facts.exit_load)], ("exit_load",)
        ),
        "minimum_sip": lambda: _section(
            "minimum_sip",
            name,
            [("Minimum SIP amount", format_inr(facts.min_sip) if facts.min_sip else None)],
            ("min_sip_investment", "sip_allowed"),
        ),
        "minimum_lumpsum": lambda: _section(
            "minimum_lumpsum",
            name,
            [
                (
                    "Minimum first investment",
                    format_inr(facts.min_first) if facts.min_first else None,
                ),
                (
                    "Minimum additional investment",
                    format_inr(facts.min_additional) if facts.min_additional else None,
                ),
            ],
            ("min_investment_amount", "mini_additional_investment", "lumpsum_allowed"),
        ),
        "elss_lock_in": lambda: _section(
            "elss_lock_in",
            name,
            [("Lock-in period", format_lock_in(facts.lock_in) if facts.lock_in else None)],
            ("lock_in",),
        ),
        "riskometer": lambda: _section(
            "riskometer",
            name,
            [
                ("Riskometer", facts.riskometer),
                ("Category", category if facts.riskometer else None),
            ],
            ("return_stats[0].risk", "category", "sub_category"),
        ),
        "benchmark": lambda: _section(
            "benchmark", name, [("Benchmark", _benchmark(facts))], ("benchmark_name", "benchmark")
        ),
        "fund_manager": lambda: _section(
            "fund_manager",
            name,
            [
                (
                    "Fund manager" if len(facts.fund_managers) == 1 else "Fund managers",
                    "; ".join(
                        f"{m.name} (since {_date(m.since)})" if m.since else m.name
                        for m in facts.fund_managers
                    )
                    or None,
                )
            ],
            ("fund_manager_details[].person_name", "fund_manager_details[].date_from"),
        ),
        "underlying_etf": lambda: _section(
            "underlying_etf",
            name,
            [
                ("Underlying fund", facts.underlying_fund),
                ("Investment objective", facts.objective if facts.underlying_fund else None),
            ],
            ("holdings[].company_name", "description"),
        ),
        "tax": lambda: _section(
            "tax",
            name,
            [
                ("Tax implication", facts.tax_impact),
                ("Stamp duty on investment", facts.stamp_duty),
            ],
            ("category_info.tax_impact", "stamp_duty"),
        ),
    }
    return [s for key in SECTION_KEYS if key in builders and (s := builders[key]()) is not None]


def _section(
    key: str,
    header: str,
    parts: list[tuple[str, str | None]],
    source_fields: tuple[str, ...],
    *,
    as_of: date | None = None,
) -> _Section | None:
    units = tuple(_sentence(label, value) for label, value in parts if value)
    if not units:
        return None
    if "scheme_name" not in source_fields:  # the header is the page's scheme name
        source_fields = ("scheme_name", *source_fields)
    return _Section(key, header, units, source_fields, as_of)


def _benchmark(facts: SchemeFacts) -> str | None:
    full, short = facts.benchmark_name, facts.benchmark_short
    if full and short and short != full:
        return f"{full} ({short})"
    return full or short


# ── Help article sections ──────────────────────────────────────────────────────


def _help_sections(article: HelpArticle) -> list[_Section]:
    return [
        _Section(
            "statement_download",
            article.title,
            article.items,
            ("initialLandingData[1].questionTitle", "initialLandingData[1].answerHtml"),
        )
    ]


# ── Chunks ─────────────────────────────────────────────────────────────────────


def chunk_id_for(scheme_id: str, section_key: str, chunk_index: int) -> str:
    return hashlib.sha256(f"{scheme_id}|{section_key}|{chunk_index}".encode()).hexdigest()[:16]


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _pack(section: _Section, max_chars: int) -> list[str]:
    """Greedy packing of whole units; every part repeats the header."""
    prefix = section.header + _SEP
    parts: list[str] = []
    current: list[str] = []
    for unit in section.units:
        candidate = prefix + " ".join([*current, unit])
        if current and len(candidate) > max_chars:
            parts.append(prefix + " ".join(current))
            current = [unit]
        else:
            current.append(unit)
    parts.append(prefix + " ".join(current))
    return parts


def chunk_source(
    source: SchemeSource,
    page: FetchedPage,
    *,
    redactor: PIIRedactor | None = None,
    max_chars: int = MAX_CHUNK_CHARS,
) -> ChunkResult:
    redactor = redactor or PIIRedactor()
    try:
        if source.document_type == "scheme_page":
            sections = _scheme_sections(parse_scheme_page(page.html))
        elif source.document_type == "help_article":
            sections = _help_sections(parse_help_article(page.html))
        else:
            raise ParseEmpty(f"no parser for document_type {source.document_type!r}")
        if not sections:
            raise ParseEmpty("page record yielded no chunks")
    except ParseEmpty as e:
        log.warning(
            PARSE_EMPTY_CODE,
            category="ingestion",
            scheme_id=source.scheme_id,
            url=source.source_url,
            detail=e.detail,
        )
        return ParseFailure(source.scheme_id, source.source_url, e.detail)

    fetched_on = to_ist(page.fetched_at).date()
    chunks: list[Chunk] = []
    redactions = 0
    for section in sections:
        parts = _pack(section, max_chars)
        if len(parts) > 1:
            log.info(
                "chunk_split",
                category="ingestion",
                scheme_id=source.scheme_id,
                section_key=section.key,
                parts=len(parts),
            )
        for index, raw in enumerate(parts):
            result = redactor.redact(_normalise(raw))
            if result.redaction_count:
                redactions += result.redaction_count
                log.info(
                    "chunk_pii_redacted",
                    category="ingestion",
                    scheme_id=source.scheme_id,
                    section_key=section.key,
                    count=result.redaction_count,
                    types=result.flags,
                )
            text = _normalise(result.text)
            chunks.append(
                Chunk(
                    chunk_id=chunk_id_for(source.scheme_id, section.key, index),
                    scheme_id=source.scheme_id,
                    source_url=source.source_url,
                    document_type=source.document_type,
                    fetched_on=fetched_on,
                    content_hash=hashlib.sha256(text.encode()).hexdigest(),
                    text=text,
                    section_key=section.key,
                    chunk_index=index,
                    as_of=section.as_of,
                    source_fields=section.source_fields,
                )
            )

    produced = {c.section_key for c in chunks}
    missing = tuple(t for t in source.topics if t not in produced)
    for topic in missing:
        log.warning("topic_missing", category="ingestion", scheme_id=source.scheme_id, topic=topic)
    log.info(
        "ingestion_parsed",
        category="ingestion",
        scheme_id=source.scheme_id,
        chunks=len(chunks),
        missing_topics=list(missing),
    )
    return ChunkedSource(
        scheme_id=source.scheme_id,
        source_url=source.source_url,
        chunks=tuple(chunks),
        missing_topics=missing,
        pii_redactions=redactions,
    )
