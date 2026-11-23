"""
contracts.py — Typed inputs/outputs between the Controller and its components.

The Controller is the only component that sees more than one of these
(architecture §8.1–8.2). Validators reject internally inconsistent results so a
buggy agent cannot hand the Composer, say, an "answered" result with no citation.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DraftType = Literal[
    "answer",
    "canonical_answer",
    "not_covered",
    "refusal",
    "performance_redirect",
    "clarify",
    "needs_human",
]
ReviewFailureType = Literal[
    "uncited_claim", "advice_language", "return_figure", "pii", "over_cap", "bad_citation"
]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Citation(_Frozen):
    url: str
    last_checked: date
    content_hash: str  # snapshot of the cited chunk at compose time


class FactsResult(_Frozen):
    status: Literal["answered", "not_covered", "ambiguous_scheme", "unavailable"]
    answer: str | None = None
    citation: Citation | None = None
    search_terms: list[str] = Field(default_factory=list)
    candidate_schemes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_status_fields(self) -> FactsResult:
        if self.status == "answered" and not (self.answer and self.citation):
            raise ValueError("an answered result needs an answer and a citation")
        if self.status == "not_covered" and not self.search_terms:
            raise ValueError("a not_covered result must name the search terms used")
        if self.status != "answered" and self.citation is not None:
            raise ValueError("only an answered result carries a citation")
        return self


class PatternResult(_Frozen):
    status: Literal["recurring", "rising", "one-off", "insufficient_data", "unavailable"]
    cluster_key: str | None = None
    count: int = Field(default=0, ge=0)
    window_start: datetime | None = None
    window_end: datetime | None = None
    comparison_counts: list[int] = Field(default_factory=list)
    freshness: datetime | None = None  # when review themes were last classified


class ComplianceFlags(_Frozen):
    flags: frozenset[Literal["advice", "returns", "pii"]] = frozenset()
    hits: list[str] = Field(default_factory=list)  # matched pattern text, never PII values

    @property
    def clean(self) -> bool:
        return not self.flags


class RoutingNote(_Frozen):
    team: str
    priority: Literal["P1", "P2", "P3"]
    reason: str


class DraftOut(_Frozen):
    draft_type: DraftType
    reply_text: str
    citation: Citation | None = None
    routing: RoutingNote
    canonical_explainer_id: str | None = None

    @model_validator(mode="after")
    def check_citation(self) -> DraftOut:
        # These make no corpus-backed factual claim (a refusal's link is an AMFI/SEBI
        # education page, checked by the Reviewer, not a corpus citation).
        may_be_uncited = {"clarify", "needs_human", "not_covered", "refusal"}
        if self.draft_type not in may_be_uncited and not self.citation:
            raise ValueError(f"a {self.draft_type} draft needs a citation")
        if self.draft_type == "canonical_answer" and not self.canonical_explainer_id:
            raise ValueError("a canonical_answer draft must name its explainer")
        return self


class ReviewResult(_Frozen):
    status: Literal["pass", "hard_fail"]
    failures: list[ReviewFailureType] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_failures(self) -> ReviewResult:
        if (self.status == "hard_fail") != bool(self.failures):
            raise ValueError("hard_fail requires failures, and pass must have none")
        return self
