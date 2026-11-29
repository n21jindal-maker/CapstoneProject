"""
refusal.py — polite refusal for out-of-scope questions (task 1.9; arch §8.4 rule 2, §9).

    refusal = refuse(classify_reason(question), registry)
    refusal.text     # what to send
    refusal.link     # the one AMFI or SEBI link in it

A refusal:

* restates the facts-only scope, in a sentence;
* says plainly what it cannot do, without lecturing;
* carries **exactly one** investor-education link, taken from the registry's ``refusal_links``
  and checked against ``refusal_link_domains``;
* is at most three sentences (the reply cap), and itself passes the compliance scan: it never
  uses return/performance figures or advice language (so the Reviewer can scan it like any draft).

Refusals are fixed templates, not model output: they cost no tokens, cannot be talked out of
the scope by the question, and hold when a question is rephrased (edge-cases 3.21, 6.4).

Which link: questions about regulation, investor rights or complaints go to SEBI's investor
site; everything else (advice, performance, general scope) goes to AMFI's mutual-fund
knowledge centre. The rule is in ``LINK_FOR_REASON``.

``refuse`` may carry one cited fact sentence from Facts when the question mixed a factual part
and an advice part (arch §8.4 rule 2, edge-case 3.7). The sentence's own citation is stored on the
draft by the Composer, not printed here, so the refusal still shows a single link.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from src.core.compliance_patterns import ComplianceScanner, compliance_scanner, split_sentences
from src.core.registry import SourceRegistry

RefusalReason = Literal["advice", "performance", "regulatory", "out_of_scope"]
REASONS: tuple[RefusalReason, ...] = ("advice", "performance", "regulatory", "out_of_scope")

AMFI: Literal["amfi"] = "amfi"
SEBI: Literal["sebi"] = "sebi"
LINK_FOR_REASON: dict[RefusalReason, Literal["amfi", "sebi"]] = {
    "advice": AMFI,
    "performance": AMFI,
    "out_of_scope": AMFI,
    "regulatory": SEBI,
}

MAX_SENTENCES = 3
SCOPE = "I can only share factual information about HDFC mutual fund schemes from official sources"

# Each template: the refusal sentence (restating the scope), then the link sentence.
_REFUSAL_SENTENCE: dict[RefusalReason, str] = {
    "advice": f"{SCOPE}, so I can't tell you whether to invest in, switch or sell a fund.",
    "performance": (
        f"{SCOPE}, so I can't forecast how a fund will perform or rank funds against each other."
    ),
    "regulatory": f"{SCOPE}, so I can't help with regulatory or complaint matters here.",
    "out_of_scope": f"{SCOPE}, and this question is outside that scope.",
}
_LINK_SENTENCE: dict[RefusalReason, str] = {
    "advice": "For general investor education, see {url}",
    "performance": "For general investor education, see {url}",
    "regulatory": "For investor rights and how to raise a complaint, see {url}",
    "out_of_scope": "For general investor education, see {url}",
}

# No trailing punctuation after the URL: a full stop would be copied into the link.
_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_TRAILING = ".,;:!?)]}"
_REGULATORY = re.compile(
    r"\b(complain\w*|grievance\w*|fraud\w*|scam\w*|ombudsman|sebi|regulat\w+|lawsuit|legal|"
    r"misselling|mis-selling|investor rights?)\b",
    re.I,
)


class RefusalLinkInvalid(RuntimeError):  # noqa: N818
    """The registry's refusal link is missing or not on ``refusal_link_domains``."""


@dataclass(frozen=True)
class Refusal:
    reason: RefusalReason
    text: str
    link: str

    @property
    def sentences(self) -> int:
        return len(split_sentences(self.text))


def classify_reason(
    question: str, scanner: ComplianceScanner = compliance_scanner
) -> RefusalReason:
    """Pick the refusal wording for a question: advice, then performance, then regulatory."""
    if scanner.scan_advice(question, "inbound"):
        return "advice"
    if scanner.scan_returns(question):
        return "performance"
    if _REGULATORY.search(question):
        return "regulatory"
    return "out_of_scope"


def link_for(reason: RefusalReason, registry: SourceRegistry) -> str:
    """The one link for *reason*, from the registry, checked against ``refusal_link_domains``."""
    which = LINK_FOR_REASON[reason]
    url = registry.sebi_education_link() if which == SEBI else registry.amfi_education_link()
    if not url or not registry.is_refusal_domain(url):
        raise RefusalLinkInvalid(
            f"refusal link for {which} is not on refusal_link_domains: {url!r}"
        )
    return url


def refuse(
    reason: RefusalReason,
    registry: SourceRegistry,
    fact_sentence: str | None = None,
) -> Refusal:
    """Build the refusal for *reason*; optionally with one factual sentence from Facts."""
    if reason not in LINK_FOR_REASON:
        raise ValueError(f"unknown refusal reason {reason!r}")
    registry.reload_if_changed()
    url = link_for(reason, registry)
    parts = [_REFUSAL_SENTENCE[reason]]
    if fact_sentence:
        fact = " ".join(fact_sentence.split())
        if len(split_sentences(fact)) != 1 or _URL.search(fact):
            raise ValueError("fact_sentence must be one sentence and contain no link")
        parts.append(fact if fact[-1] in ".!?" else fact + ".")
    parts.append(_LINK_SENTENCE[reason].format(url=url))
    return Refusal(reason=reason, text=" ".join(parts), link=url)


def validate_refusal(
    text: str,
    registry: SourceRegistry,
    scanner: ComplianceScanner = compliance_scanner,
) -> list[str]:
    """Problems with a refusal text; empty when it is acceptable (used by tests and the Reviewer)."""
    problems: list[str] = []
    links = [u.rstrip(_TRAILING) for u in _URL.findall(text)]
    if len(links) != 1:
        problems.append(f"expected exactly one link, found {len(links)}")
    elif not registry.is_refusal_domain(links[0]):
        problems.append("link is not on refusal_link_domains")
    elif links[0] not in (registry.amfi_education_link(), registry.sebi_education_link()):
        problems.append("link is not one of the registry's refusal_links")
    if len(split_sentences(text)) > MAX_SENTENCES:
        problems.append(f"more than {MAX_SENTENCES} sentences")
    if "factual information" not in text:
        problems.append("does not restate the facts-only scope")
    if scanner.scan_advice(text, "outbound"):
        problems.append("contains advice language")
    if scanner.scan_returns(text):
        problems.append("contains return or performance language")
    return problems
