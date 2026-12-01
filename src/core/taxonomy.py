"""
taxonomy.py — Loader for config/theme_taxonomy.yaml (architecture §4.4).

    from src.core.taxonomy import taxonomy

    taxonomy.is_valid_cluster_key("fees_charges:exit_load")   # True
    taxonomy.match_fee_topics("Why was I charged an exit load?")  # ["exit_load"]
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "theme_taxonomy.yaml"
FEE_THEME = "fees_charges"
OTHER_THEME = "other"
GENERIC_THEME = "generic_feedback"  # praise and short sentiment: the clusterer pre-filter


class Subtopic(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    description: str = ""  # shown to the clusterer's model


class Theme(BaseModel):
    label: str
    description: str
    reportable: bool = True
    #: Words that make even a very short review worth classifying (the clusterer pre-filter).
    prefilter_keywords: list[str] = Field(default_factory=list)
    subtopics: dict[str, Subtopic]


class Taxonomy(BaseModel):
    version: int
    themes: dict[str, Theme]
    other_share_warning: float = Field(ge=0.0, le=1.0)
    other_share_min_reviews: int = Field(default=10, ge=1)

    @model_validator(mode="after")
    def check_rules(self) -> Taxonomy:
        for special in (OTHER_THEME, GENERIC_THEME):
            if special not in self.themes or self.themes[special].reportable:
                raise ValueError(f"taxonomy needs a non-reportable {special!r} theme")
        if len(self.reportable_themes) > 5:
            raise ValueError("at most 5 reportable themes (problem statement: ≤5 themes)")
        if FEE_THEME not in self.themes:
            raise ValueError(f"taxonomy needs a '{FEE_THEME}' theme")
        seen: dict[str, str] = {}
        for name, sub in self.themes[FEE_THEME].subtopics.items():
            for kw in sub.keywords:
                key = kw.lower()
                if key in seen:
                    # Overlapping keywords would make canonical matching ambiguous.
                    raise ValueError(f"keyword {kw!r} is in both {seen[key]!r} and {name!r}")
                seen[key] = name
        return self

    @property
    def reportable_themes(self) -> list[str]:
        return [tid for tid, t in self.themes.items() if t.reportable]

    @property
    def cluster_keys(self) -> list[str]:
        return [f"{tid}:{sub}" for tid, t in self.themes.items() for sub in t.subtopics]

    @property
    def fee_topics(self) -> list[str]:
        return list(self.themes[FEE_THEME].subtopics)

    def is_valid_cluster_key(self, key: str) -> bool:
        return key in self.cluster_keys

    def match_fee_topics(self, text: str) -> list[str]:
        """Fee subtopics whose keywords appear in *text* (word-boundary, case-insensitive)."""
        lowered = text.lower()
        return [
            name
            for name, sub in self.themes[FEE_THEME].subtopics.items()
            if any(re.search(rf"\b{re.escape(kw.lower())}\b", lowered) for kw in sub.keywords)
        ]


def load_taxonomy(path: Path = DEFAULT_PATH) -> Taxonomy:
    with open(path, encoding="utf-8") as f:
        return Taxonomy.model_validate(yaml.safe_load(f))


taxonomy = load_taxonomy()
