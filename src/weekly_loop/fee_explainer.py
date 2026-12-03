"""
fee_explainer.py — the fee explainer: at most 6 facts about the week's top fee confusion (plan task 2.8).

    outcome = await FeeExplainerGenerator().generate(result.top_fee_confusion)
    if outcome.explainer: ...            # bullets, exactly 2 source links, last-checked date
    else: outcome.skipped_reason         # "no_fee_confusion" | "explainer_not_covered"

Facts come **only** from corpus chunks of the fee topic (no similarity search: a metadata filter on the
chunk's ``section_key``, so the same corpus always gives the same chunks). For ``exit_load`` and
``expense_ratio`` that is the chunk of the same name on each scheme page; ``stamp_duty`` lives in the
``tax`` chunk, so only its stamp-duty sentence is kept. Each source page contributes one chunk.

* **Skipped, never guessed.** No fee confusion, a subtopic without keywords (brokerage, other charges:
  no corpus page covers them), or fewer than 2 distinct source pages with the topic means no explainer,
  reason ``explainer_not_covered``. The model is never asked to explain from general knowledge.
* **Exactly 2 sources.** The first two distinct allowlisted pages (sorted by URL, so the choice is
  stable). Allowlisting is checked now, not only when the page was ingested. The last-checked date is
  the earliest ``fetched_on`` of the two cited chunks.
* **The model only words the facts.** It sees the two chunks and writes at most 6 bullets, each tagged
  with the source it comes from. Code checks the tags, that both sources are used, that every figure is
  in the tagged chunk, and that there is no PII, advice or return figure; one retry lists the problems.
* **Extractive fallback.** If the model is unavailable, over budget, or still wrong after the retry, the
  bullets are the chunks' own sentences: plainer wording, the same facts, the same sources. The
  explainer is therefore never lost to a model problem, and ``fallback_reason`` says why.

The full validator list (task 2.9) runs again before publishing. Logging carries counts only.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from src.core.compliance_patterns import ComplianceScanner, compliance_scanner, split_sentences
from src.core.config import settings
from src.core.llm import LLMClient, llm_client
from src.core.logging import get_logger
from src.core.pii import PIIRedactor, pii_redactor
from src.core.rate_limit import LLMBudgetExceeded
from src.core.registry import SourceRegistry
from src.core.taxonomy import FEE_THEME, Taxonomy, taxonomy
from src.core.vector_store import VectorStore, vector_store
from src.weekly_loop.clusterer import FeeConfusion

log = get_logger(__name__)

PROMPT_VERSION = "fee_explainer.v1"
MAX_BULLETS = 6
N_SOURCES = 2
MAX_BULLET_WORDS = 40
MAX_BUDGET_WAIT_SECONDS = 120
MAX_BUDGET_RETRIES = 6

NO_FEE_CONFUSION = "no_fee_confusion"
NOT_COVERED = "explainer_not_covered"

#: Which corpus section holds each fee subtopic. Only these subtopics can have an explainer.
FEE_TOPIC_SECTIONS: dict[str, str] = {
    "exit_load": "exit_load",
    "expense_ratio": "expense_ratio",
    "stamp_duty": "tax",  # one sentence of the tax chunk
}

Sleeper = Callable[[float], Awaitable[None]]
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_URL = re.compile(r"https?://\S+|www\.\S+", re.I)
_TAG = re.compile(r"\[\s*(\d+)\s*\]")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)\s*$")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUMBER.findall(text)}


@dataclass(frozen=True)
class FeeFact:
    """One source page's chunk for the fee topic, reduced to the sentences about that topic."""

    chunk_id: str
    source_url: str
    fetched_on: date
    text: str


@dataclass(frozen=True)
class FeeExplainer:
    fee_topic: str
    title: str
    bullets: tuple[str, ...]
    sources: tuple[str, ...]  # exactly 2 distinct corpus URLs
    last_checked: date  # earliest fetched_on of the cited chunks
    chunk_ids: tuple[str, ...]
    model: str
    tokens: int
    prompt_version: str
    #: None when the model wrote the bullets; otherwise why they are the chunks' own sentences.
    fallback_reason: str | None = None

    @property
    def text(self) -> str:
        lines = [f"Fee explainer: {self.title}", *(f"- {b}" for b in self.bullets)]
        lines.append("Sources: " + " | ".join(self.sources))
        lines.append(f"Last checked: {self.last_checked.day} {self.last_checked:%b %Y}")
        return "\n".join(lines)


@dataclass(frozen=True)
class ExplainerOutcome:
    """Either an explainer or the reason there is none (a skip is a normal result, not an error)."""

    fee_topic: str | None
    explainer: FeeExplainer | None = None
    skipped_reason: str | None = None


class FeeExplainerGenerator:
    def __init__(
        self,
        llm: LLMClient | None = None,
        *,
        store: VectorStore | None = None,
        registry: SourceRegistry | None = None,
        tax: Taxonomy | None = None,
        scanner: ComplianceScanner | None = None,
        redactor: PIIRedactor | None = None,
        max_completion_tokens: int | None = None,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        self._llm = llm or llm_client
        self._store = store or vector_store
        self._registry = registry or SourceRegistry()
        self._tax = tax or taxonomy
        self._scanner = scanner or compliance_scanner
        self._redactor = redactor or pii_redactor
        self._max_tokens = max_completion_tokens or settings.fee_explainer_max_completion_tokens
        self._sleep = sleep

    # ── Corpus facts ───────────────────────────────────────────────────────────

    def topic_facts(self, fee_topic: str) -> list[FeeFact]:
        """
        One fact per allowlisted source page for *fee_topic*, sorted by URL. Chunks come from a
        metadata filter on ``section_key``; only sentences naming the topic (the subtopic's
        keywords) are kept, so a ``tax`` chunk contributes its stamp-duty sentence alone.
        """
        section = FEE_TOPIC_SECTIONS.get(fee_topic)
        subtopic = self._tax.themes[FEE_THEME].subtopics.get(fee_topic)
        if section is None or subtopic is None or not subtopic.keywords:
            return []
        keywords = [k.lower() for k in subtopic.keywords]
        found = self._store.collection.get(
            where={"section_key": section}, include=["documents", "metadatas"]
        )
        facts: dict[str, FeeFact] = {}
        rows = zip(found["ids"], found["documents"] or [], found["metadatas"] or [], strict=True)
        for chunk_id, document, meta in sorted(rows, key=lambda r: (r[2]["source_url"], r[0])):
            url = meta["source_url"]
            if url in facts or not self._registry.is_citation_allowed(url):
                continue
            kept = [s for s in split_sentences(document) if any(k in s.lower() for k in keywords)]
            if not kept:
                continue
            facts[url] = FeeFact(
                chunk_id=chunk_id,
                source_url=url,
                fetched_on=date.fromisoformat(meta["fetched_on"]),
                text=" ".join(kept),
            )
        return list(facts.values())

    # ── Prompt and checks ──────────────────────────────────────────────────────

    @staticmethod
    def _system_prompt(title: str) -> str:
        return (
            f"You write a short factual explainer about {title.lower()} using ONLY the FACTS given. "
            "Facts only: no advice, no opinions, no comparisons, no predictions, no recommendations. "
            "Never use knowledge from outside FACTS. "
            f"Reply with at most {MAX_BULLETS} bullets, one fact per line, each starting with '- '. "
            f"Each bullet is one short sentence (at most {MAX_BULLET_WORDS} words) that names the fund and the "
            f"fee term ({title.lower()}), copies every number, percentage and amount exactly as written, "
            "and ends with the number of the fact it comes from in square brackets, for example [1]. "
            "Use every fact at least once. Do not write links, headings or any other text."
        )

    @staticmethod
    def _user_prompt(facts: list[FeeFact], problems: list[str]) -> str:
        block = "\n".join(f"[{i}] {f.text}" for i, f in enumerate(facts, 1))
        prompt = f"FACTS:\n{block}"
        if problems:
            prompt += "\n\nYour previous reply had these problems, fix them:\n" + "\n".join(
                f"- {p}" for p in problems
            )
        return prompt

    def _parse(self, reply: str, facts: list[FeeFact]) -> tuple[list[tuple[str, int]], list[str]]:
        """(bullet text, fact number) pairs, and the problems found."""
        problems: list[str] = []
        bullets: list[tuple[str, int]] = []
        for line in (reply or "").splitlines():
            match = _BULLET.match(line)
            if not match:
                continue
            raw = match.group(1)
            tags = {int(t) for t in _TAG.findall(raw)}
            text = re.sub(r"\s+", " ", _TAG.sub("", _URL.sub("", raw))).strip(" *`")
            text = re.sub(r"\s+([.,;:])", r"", text)  # a removed tag can leave "Nil ."
            if len(tags) != 1 or not tags <= set(range(1, len(facts) + 1)):
                problems.append(f"bullet {len(bullets) + 1} must end with exactly one fact number")
                continue
            bullets.append((text, next(iter(tags))))
        if not bullets:
            problems.append("no bullets were found")
        if len(bullets) > MAX_BULLETS:
            problems.append(f"there are {len(bullets)} bullets; the limit is {MAX_BULLETS}")
        used = {n for _, n in bullets}
        for n in range(1, len(facts) + 1):
            if n not in used:
                problems.append(f"fact [{n}] is not used")
        for i, (text, n) in enumerate(bullets, 1):
            if len(text.split()) > MAX_BULLET_WORDS:
                problems.append(f"bullet {i} is longer than {MAX_BULLET_WORDS} words")
            if not _numbers(text) <= _numbers(facts[n - 1].text):
                problems.append(f"bullet {i} has a figure that is not in fact [{n}]")
            if self._redactor.contains_pii(text):
                problems.append(f"bullet {i} contains personal data")
            if self._scanner.scan_returns(text) or self._scanner.scan_advice(text, "outbound"):
                problems.append(f"bullet {i} contains advice or a return figure")
        return bullets, problems

    async def _ask(self, prompt: str, title: str) -> tuple[str, str, int]:
        for _ in range(MAX_BUDGET_RETRIES):
            try:
                response = await self._llm.generate(
                    prompt,
                    system_prompt=self._system_prompt(title),
                    temperature=0.0,
                    max_tokens=self._max_tokens,
                )
            except LLMBudgetExceeded as exc:
                wait = exc.retry_after
                if exc.daily or wait is None or wait > MAX_BUDGET_WAIT_SECONDS:
                    raise
                await self._sleep(wait + 1)
                continue
            if response.finish_reason == "length":  # cut off: do not trust half a list
                return "", response.model, response.prompt_tokens + response.completion_tokens
            return (
                response.text,
                response.model,
                response.prompt_tokens + response.completion_tokens,
            )
        raise RuntimeError("budget:waited_too_long")

    # ── Public API ─────────────────────────────────────────────────────────────

    async def generate(self, fee: FeeConfusion | None) -> ExplainerOutcome:
        """The explainer for *fee* (the window's top fee confusion), or why there is none."""
        if fee is None:
            return self._skip(None, NO_FEE_CONFUSION)
        if not fee.explainable:  # the clusterer already knows: no keywords means no corpus page
            return self._skip(fee.subtopic, NOT_COVERED)
        facts = await asyncio.to_thread(self.topic_facts, fee.subtopic)
        if len(facts) < N_SOURCES:
            return self._skip(fee.subtopic, NOT_COVERED)
        facts = facts[:N_SOURCES]
        title = fee.subtopic.replace("_", " ").capitalize()

        bullets: list[str] | None = None
        model, tokens, fallback = "extractive", 0, None
        if self._llm.provider_name == "mock":
            fallback = "no_llm_provider"
        else:
            try:
                bullets, model, tokens = await self._worded(facts, title)
                if bullets is None:
                    fallback = "ungrounded"
            except LLMBudgetExceeded as exc:
                fallback = f"llm_budget:{exc.kind}"
            except Exception as exc:  # noqa: BLE001 - a provider can raise many unrelated types
                fallback = f"model_error:{type(exc).__name__}"
        if bullets is None:
            bullets = [f.text for f in facts]  # the chunks' own sentences

        bullets = list(dict.fromkeys(bullets))  # both pages can state the same fact: say it once
        explainer = FeeExplainer(
            fee_topic=fee.subtopic,
            title=title,
            bullets=tuple(bullets),
            sources=tuple(f.source_url for f in facts),
            last_checked=min(f.fetched_on for f in facts),
            chunk_ids=tuple(f.chunk_id for f in facts),
            model=model,
            tokens=tokens,
            prompt_version=PROMPT_VERSION,
            fallback_reason=fallback,
        )
        log.info(
            "fee_explainer",
            category="weekly",
            fee_topic=fee.subtopic,
            bullets=len(bullets),
            fallback_reason=fallback,
            tokens=tokens,
            prompt_version=PROMPT_VERSION,
        )
        return ExplainerOutcome(fee.subtopic, explainer=explainer)

    async def _worded(self, facts: list[FeeFact], title: str) -> tuple[list[str] | None, str, int]:
        """The model's bullets after at most one retry, or None when they stay unusable."""
        problems: list[str] = []
        model, total = "", 0
        for _attempt in range(2):
            reply, model, used = await self._ask(self._user_prompt(facts, problems), title)
            total += used
            bullets, problems = self._parse(reply, facts)
            if not problems:
                return [text for text, _ in bullets], model, total
        log.warning("fee_explainer_unusable", category="weekly", problems=len(problems))
        return None, model, total

    @staticmethod
    def _skip(fee_topic: str | None, reason: str) -> ExplainerOutcome:
        log.info("fee_explainer_skipped", category="weekly", fee_topic=fee_topic, reason=reason)
        return ExplainerOutcome(fee_topic, skipped_reason=reason)


def explainer_summary(explainer: FeeExplainer) -> dict[str, Any]:
    """Counts and identifiers only, for logs and the run record."""
    return {
        "fee_topic": explainer.fee_topic,
        "bullets": len(explainer.bullets),
        "sources": len(explainer.sources),
        "last_checked": explainer.last_checked.isoformat(),
        "fallback_reason": explainer.fallback_reason,
        "prompt_version": explainer.prompt_version,
    }
