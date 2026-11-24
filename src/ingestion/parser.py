"""
parser.py — Groww page parser (plan task 1.2).

Turns a fetched page into verified facts. Groww pages are Next.js pages that
embed their data in ``<script id="__NEXT_DATA__">``; the parser reads that JSON
and never HTML selectors, whose class names carry build hashes
(Docs/source-mapping.md D1, D2).

Only fields checked against what the page displays are read (source-mapping §3).
The traps of source-mapping §5 are handled here:
  - ``fund_manager`` and ``nfo_risk`` are stale: use ``fund_manager_details`` and
    ``return_stats[0].risk``;
  - ``category_info`` is wrong except ``tax_impact``;
  - a 0 minimum, or one whose ``*_allowed`` flag is false, means "not offered";
  - manager start dates are IST midnight stored as UTC.

A page that fetched fine but has no usable record raises ``ParseEmpty``
(log code ``ingestion_parse_empty``, distinct from ``ingestion_fetch_failed``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup, NavigableString, Tag

from src.core.clock import to_ist

PARSE_EMPTY_CODE = "ingestion_parse_empty"

#: A mutual-fund holding is the underlying fund only if it is most of the portfolio.
_UNDERLYING_MIN_WEIGHT = 50.0

_NEXT_DATA = re.compile(
    r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(?P<body>.*?)</script>', re.DOTALL | re.IGNORECASE
)
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;:!?)])")
_UI_PROMPT = re.compile(r"\b(click|tap|press)\b.*\b(button|link)\b.*\bbelow\b", re.IGNORECASE)


class ParseEmpty(Exception):
    """The page fetched fine but yielded no usable record (likely a redesign)."""

    code = PARSE_EMPTY_CODE

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class FundManager:
    name: str
    since: date | None


@dataclass(frozen=True)
class SchemeFacts:
    scheme_name: str
    fund_house: str | None
    category: str | None
    sub_category: str | None
    plan: str | None
    objective: str | None
    expense_ratio: Decimal | None
    expense_ratio_as_of: date | None
    exit_load: str | None
    min_sip: int | None
    min_first: int | None
    min_additional: int | None
    lock_in: tuple[int, int, int] | None  # (years, months, days)
    riskometer: str | None
    benchmark_name: str | None
    benchmark_short: str | None
    fund_managers: tuple[FundManager, ...]
    underlying_fund: str | None
    tax_impact: str | None
    stamp_duty: str | None


@dataclass(frozen=True)
class HelpArticle:
    title: str
    items: tuple[str, ...]  # paragraphs and numbered steps, in reading order


# ── Page JSON ──────────────────────────────────────────────────────────────────


def _next_data(html: str) -> dict[str, Any]:
    match = _NEXT_DATA.search(html)
    if not match:
        raise ParseEmpty("no __NEXT_DATA__ script on the page")
    try:
        data = json.loads(match.group("body"))
    except json.JSONDecodeError as e:
        raise ParseEmpty(f"__NEXT_DATA__ is not valid JSON: {e.msg}") from e
    page_props = (data.get("props") or {}).get("pageProps") if isinstance(data, dict) else None
    if not isinstance(page_props, dict):
        raise ParseEmpty("__NEXT_DATA__ has no props.pageProps")
    return page_props


# ── Value helpers ──────────────────────────────────────────────────────────────


def _text(value: Any) -> str | None:
    """A displayable string, or None for null / empty / the page's "--" placeholder."""
    if value is None:
        return None
    text = " ".join(str(value).replace("\xa0", " ").split())
    return None if text in ("", "--") else text


def _amount(value: Any, allowed: Any) -> int | None:
    if allowed is not True:
        return None
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _ist_date(value: Any) -> date | None:
    """'2023-06-21T18:30:00.000Z' → 2023-06-22 (the IST calendar date)."""
    text = _text(value)
    if text is None:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return to_ist(moment).date()


def _calendar_date(value: Any) -> date | None:
    """'2026-11-19T00:00:00' (no zone: already a calendar date) → 2026-11-19."""
    text = _text(value)
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


# ── Scheme pages ───────────────────────────────────────────────────────────────


def parse_scheme_page(html: str) -> SchemeFacts:
    record = _next_data(html).get("mfServerSideData")
    if not isinstance(record, dict):
        raise ParseEmpty("__NEXT_DATA__ has no mfServerSideData record")
    scheme_name = _text(record.get("scheme_name"))
    if scheme_name is None:
        raise ParseEmpty("mfServerSideData has no scheme_name")

    expense_ratio = _decimal(record.get("expense_ratio"))
    return SchemeFacts(
        scheme_name=scheme_name,
        fund_house=_text(record.get("fund_house")),
        category=_text(record.get("category")),
        sub_category=_text(record.get("sub_category")),
        plan=_text(" ".join(filter(None, (record.get("plan_type"), record.get("scheme_type"))))),
        objective=_text(record.get("description")),
        expense_ratio=expense_ratio,
        expense_ratio_as_of=_expense_as_of(record, expense_ratio),
        exit_load=_text(record.get("exit_load")),
        min_sip=_amount(record.get("min_sip_investment"), record.get("sip_allowed")),
        min_first=_amount(record.get("min_investment_amount"), record.get("lumpsum_allowed")),
        min_additional=_amount(
            record.get("mini_additional_investment"), record.get("lumpsum_allowed")
        ),
        lock_in=_lock_in(record.get("lock_in")),
        riskometer=_riskometer(record.get("return_stats")),
        benchmark_name=_text(record.get("benchmark_name")),
        benchmark_short=_text(record.get("benchmark")),
        fund_managers=_fund_managers(record.get("fund_manager_details")),
        underlying_fund=_underlying_fund(record.get("holdings")),
        tax_impact=_text((record.get("category_info") or {}).get("tax_impact")),
        stamp_duty=_text(record.get("stamp_duty")),
    )


def _expense_as_of(record: dict[str, Any], current: Decimal | None) -> date | None:
    """The as-of date of the latest history entry, only if it is the current ratio."""
    history = record.get("historic_fund_expense")
    if current is None or not isinstance(history, list) or not history:
        return None
    latest = history[0] if isinstance(history[0], dict) else {}
    if _decimal(latest.get("expense_ratio")) != current:
        return None
    return _calendar_date(latest.get("as_on_date"))


def _lock_in(value: Any) -> tuple[int, int, int] | None:
    if not isinstance(value, dict):
        return None
    parts = tuple(int(value.get(k) or 0) for k in ("years", "months", "days"))
    return parts if any(parts) else None


def _riskometer(return_stats: Any) -> str | None:
    if not isinstance(return_stats, list) or not return_stats:
        return None
    first = return_stats[0] if isinstance(return_stats[0], dict) else {}
    return _text(first.get("risk"))


def _fund_managers(details: Any) -> tuple[FundManager, ...]:
    if not isinstance(details, list):
        return ()
    managers = []
    for entry in details:
        if not isinstance(entry, dict):
            continue
        name = _text(entry.get("person_name"))
        if name:
            managers.append(FundManager(name, _ist_date(entry.get("date_from"))))
    return tuple(managers)


def _underlying_fund(holdings: Any) -> str | None:
    if not isinstance(holdings, list):
        return None
    candidates = [
        h
        for h in holdings
        if isinstance(h, dict)
        and h.get("nature_name") == "MF"
        and (_decimal(h.get("corpus_per")) or 0) >= _UNDERLYING_MIN_WEIGHT
    ]
    if not candidates:
        return None
    best = max(candidates, key=lambda h: _decimal(h.get("corpus_per")) or 0)
    return _text(best.get("company_name"))


# ── Help articles ──────────────────────────────────────────────────────────────


def parse_help_article(html: str) -> HelpArticle:
    landing = _next_data(html).get("initialLandingData")
    article = landing[1] if isinstance(landing, list) and len(landing) > 1 else None
    if not isinstance(article, dict):
        raise ParseEmpty("help page has no article (initialLandingData[1] is missing or null)")
    title = _text(article.get("questionTitle"))
    answer = article.get("answerHtml")
    if title is None or not _text(answer):
        raise ParseEmpty("help article has no title or answer")

    body = BeautifulSoup(answer, "lxml").body
    items = tuple(item for item in _blocks(body) if not _UI_PROMPT.search(item)) if body else ()
    if not items:
        raise ParseEmpty("help article answer has no text")
    return HelpArticle(title=title, items=items)


def _clean(text: str) -> str:
    return _SPACE_BEFORE_PUNCT.sub(r"\1", " ".join(text.replace("\xa0", " ").split()))


def _blocks(node: Tag) -> list[str]:
    """Paragraphs and list items of *node*, in reading order."""
    items: list[str] = []
    for child in node.children:
        if isinstance(child, NavigableString):
            text = _clean(str(child))
            if text:
                items.append(text)
        elif isinstance(child, Tag):
            if child.name == "ol":
                items.extend(f"{n}. {_li_text(li)}" for n, li in enumerate(_items(child), 1))
            elif child.name == "ul":
                items.extend(f"- {_li_text(li)}" for li in _items(child))
            elif child.find(["ol", "ul"]):
                items.extend(_blocks(child))
            else:
                text = _clean(child.get_text(" "))
                if text:
                    items.append(text)
    return items


def _items(list_tag: Tag) -> list[Tag]:
    return [li for li in list_tag.find_all("li", recursive=False)]


def _li_text(li: Tag) -> str:
    """A list item's own text, with any nested list joined on with '; '."""
    own = _clean(
        " ".join(
            str(part) if isinstance(part, NavigableString) else part.get_text(" ")
            for part in li.children
            if not (isinstance(part, Tag) and part.name in ("ol", "ul"))
        )
    )
    nested = [
        _li_text(sub) for lst in li.find_all(["ol", "ul"], recursive=False) for sub in _items(lst)
    ]
    return _clean(" ".join([own, "; ".join(nested)])) if nested else own
