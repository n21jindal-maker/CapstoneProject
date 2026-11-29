"""
retriever.py — RAG retrieval over the shared corpus (task 1.7).

Not plain nearest-neighbour search: the plan's Retrieval Strategy (measured on the real
corpus) is a short pipeline,

    1. resolve the scheme(s) named in the question (aliases from the registry);
    2. route the question to a ``section_key`` (embedding topic router);
    3. take the chunks of that section, for the named scheme(s) — help articles always eligible;
    4. rank only those candidates: the router's preferred section first, then cosine similarity.

Outcomes (``RetrievalResult.status``):

    answer            top-k hits, best first, with scores
    not_covered       ``reason`` says why (and ``search_terms`` are what was searched for)
    ambiguous_scheme  topic differs by scheme and none was named (task 1.15 builds the reply)

There is no unfiltered fallback: a question the router cannot place is "not covered".

    result = Retriever(vector_store).retrieve("What is the exit load of HDFC Mid Cap?")
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from src.core.config import settings
from src.core.embedder import Embedder, get_embedder
from src.core.logging import get_logger
from src.core.registry import SchemeSource, SourceRegistry
from src.core.vector_store import Hit, VectorStore

log = get_logger(__name__)

Status = Literal["answer", "not_covered", "ambiguous_scheme"]

# not_covered reasons — distinct, so logs can tell "genuinely out of corpus" from "not ingested yet"
CORPUS_EMPTY = "corpus_empty"  # nothing ingested (edge-case 1.16)
EMPTY_QUESTION = "empty_question"
UNKNOWN_SCHEME = "unknown_scheme"  # names a scheme/AMC outside the registry (edge-case 1.17)
TOPIC_UNPLACED = "topic_unplaced"  # router similarity below the floor
TOPIC_MISSING = "topic_missing"  # topic is known, but the named scheme has no such chunk
BELOW_FLOOR = "below_floor"  # best chunk under the sanity floor
UNSUPPORTED_ATTRIBUTE = "unsupported_attribute"  # asks only for something never ingested (NAV...)

_NAME_NOISE = frozenset({"fund", "direct", "plan", "growth", "of", "the", "mutual"})
_QUERY_NOISE = re.compile(r"\b(hdfc|fund|funds|mutual|direct|growth|plan)\b", re.I)
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "of",
        "for",
        "to",
        "in",
        "on",
        "at",
        "by",
        "with",
        "and",
        "or",
        "what",
        "whats",
        "which",
        "who",
        "how",
        "do",
        "does",
        "did",
        "can",
        "could",
        "would",
        "should",
        "i",
        "me",
        "my",
        "you",
        "your",
        "it",
        "its",
        "this",
        "that",
        "there",
        "tell",
        "give",
        "about",
        "please",
        "many",
        "much",
        "today",
        "current",
        "currently",
        "latest",
        "now",
    ]
)
_GENERIC_AFTER_AMC = frozenset({"mutual", "mf", "the", "a", "any", "this", "that", "mutuals"})
_AMC_PATTERN = re.compile(r"\bhdfc\s+((?:[a-z\-]+\s+){0,4}?)(?:fund|scheme)\b")


@dataclass(frozen=True)
class RetrievalResult:
    status: Status
    hits: tuple[Hit, ...] = ()
    reason: str | None = None
    topics: tuple[str, ...] = ()
    scheme_ids: tuple[str, ...] = ()  # schemes the question named
    candidate_scheme_ids: tuple[str, ...] = ()  # for ambiguous_scheme: what could be meant
    search_terms: tuple[str, ...] = ()
    #: Never-ingested attributes the question also asked for ("nav"); the answer must say so.
    unsupported_terms: tuple[str, ...] = ()
    topic_scores: dict[str, float] = field(default_factory=dict)

    @property
    def answered(self) -> bool:
        return self.status == "answer"


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower().replace("-", " "))).strip()


def _contains(norm_text: str, phrase: str) -> bool:
    return f" {phrase} " in f" {norm_text} "


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def derive_aliases(source: SchemeSource) -> list[str]:
    """Names users call a scheme by: from ``scheme_name``, plus the registry's ``aliases``."""
    words = [w for w in normalise(source.scheme_name).split() if w not in _NAME_NOISE]
    short = [w for w in words if w != "hdfc"]
    names = {" ".join(words), " ".join(short), "".join(short)}
    names |= {normalise(a) for a in source.aliases}
    return sorted((n for n in names if n), key=len, reverse=True)


class Retriever:
    def __init__(
        self,
        store: VectorStore,
        embedder: Embedder | None = None,
        registry: SourceRegistry | None = None,
        *,
        descriptors_path: Path | str | None = None,
        topic_threshold: float | None = None,
        topic_margin: float | None = None,
        score_floor: float | None = None,
        top_k: int | None = None,
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._registry = registry
        self._descriptors_path = Path(descriptors_path or settings.topic_descriptors_path)
        self.topic_threshold = (
            settings.rag_topic_threshold if topic_threshold is None else topic_threshold
        )
        self.topic_margin = settings.rag_topic_margin if topic_margin is None else topic_margin
        self.score_floor = settings.rag_score_threshold if score_floor is None else score_floor
        self.top_k = top_k or settings.rag_top_k
        self._ready = False
        self._aliases: dict[str, list[str]] = {}
        self._topics: list[str] = []
        self._descriptor_vectors: list[list[float]] = []
        self._unknown_terms: list[str] = []
        self._unsupported_terms: list[str] = []

    @property
    def registry(self) -> SourceRegistry:
        if self._registry is None:
            self._registry = SourceRegistry()
        return self._registry

    # ── Start-up (lazy) ────────────────────────────────────────────────────────

    @property
    def embedder(self) -> Embedder:
        if self._embedder is None:
            self._embedder = get_embedder()
        return self._embedder

    def _load(self) -> None:
        if self._ready:
            return
        registry = self.registry
        self._aliases = {
            s.scheme_id: derive_aliases(s)
            for s in registry.active_schemes()  # help articles are scheme-independent
        }
        raw = yaml.safe_load(self._descriptors_path.read_text(encoding="utf-8"))
        self._unknown_terms = [normalise(t) for t in raw.get("unknown_scheme_terms", [])]
        self._unsupported_terms = sorted(
            (normalise(t) for t in raw.get("unsupported_terms", [])), key=len, reverse=True
        )
        topics: list[str] = []
        texts: list[str] = []
        for topic, phrases in raw["topics"].items():
            for phrase in phrases:
                topics.append(topic)
                texts.append(phrase)
        # Model guard: refuse to run against a collection built by a different model.
        ident = self.embedder.identity
        self._store.bind_model(ident.model, ident.revision, ident.dimension)
        # Descriptors go through the passage path (no instruction), like corpus chunks.
        self._descriptor_vectors = self.embedder.embed_passages(texts)
        self._topics = topics
        self._ready = True

    # ── Pipeline steps ─────────────────────────────────────────────────────────

    def resolve_schemes(self, question: str) -> list[str]:
        self._load()
        qn = normalise(question)
        return [
            sid for sid, aliases in self._aliases.items() if any(_contains(qn, a) for a in aliases)
        ]

    def _names_unknown_scheme(self, question: str, named: list[str]) -> bool:
        qn = normalise(question)
        if any(_contains(qn, term) for term in self._unknown_terms):
            return True
        if named:
            return False
        # "HDFC <something> fund" where <something> is not a scheme we hold.
        m = _AMC_PATTERN.search(qn)
        return bool(m and set(m.group(1).split()) - _GENERIC_AFTER_AMC)

    def _strip_scheme_words(self, question: str, named: list[str]) -> str:
        out = question
        for sid in named:
            for alias in self._aliases[sid]:
                out = re.sub(re.escape(alias), " ", out, flags=re.I)
        out = re.sub(r"\s+", " ", _QUERY_NOISE.sub(" ", out)).strip()
        return out or question

    def _remove_unsupported(self, text: str) -> tuple[str, tuple[str, ...]]:
        """Drop never-ingested attribute phrases from *text*; return the rest and what was found."""
        norm_text = normalise(text)
        found = []
        for term in self._unsupported_terms:
            if _contains(norm_text, term):
                found.append(term)
                pattern = rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
                norm_text = normalise(re.sub(pattern, " ", norm_text))
        return norm_text, tuple(found)

    def route_topics(self, routing_text: str) -> tuple[list[str], dict[str, float]]:
        """Return the matching section(s) and every section's best similarity."""
        qv = self.embedder.embed_query(routing_text)
        best: dict[str, float] = {}
        for topic, vec in zip(self._topics, self._descriptor_vectors, strict=True):
            best[topic] = max(best.get(topic, -1.0), _dot(qv, vec))
        ranked = sorted(best.items(), key=lambda kv: -kv[1])
        (t1, v1) = ranked[0]
        if v1 < self.topic_threshold:
            return [], best
        topics = [t1]
        if len(ranked) > 1:
            t2, v2 = ranked[1]
            if v2 >= self.topic_threshold and v1 - v2 < self.topic_margin:
                topics.append(t2)  # e.g. "minimum investment": SIP or lumpsum
        return topics, best

    @staticmethod
    def _search_terms(text: str) -> tuple[str, ...]:
        terms = [w for w in normalise(text).split() if w not in _STOPWORDS]
        return tuple(dict.fromkeys(terms))[:8]

    # ── Public API ─────────────────────────────────────────────────────────────

    def retrieve(self, question: str, top_k: int | None = None) -> RetrievalResult:
        result = self._retrieve(question, top_k or self.top_k)
        log.info(
            "retrieval",
            category="retrieval",
            status=result.status,
            reason=result.reason,
            topics=list(result.topics),
            schemes=list(result.scheme_ids),
            top_score=round(result.hits[0].score, 3) if result.hits else None,
        )  # the question text is deliberately not logged
        return result

    def _retrieve(self, question: str, top_k: int) -> RetrievalResult:
        terms = self._search_terms(question)
        if not question.strip():
            return RetrievalResult("not_covered", reason=EMPTY_QUESTION)
        self._load()
        if self._store.count() == 0:
            return RetrievalResult("not_covered", reason=CORPUS_EMPTY, search_terms=terms)

        named = self.resolve_schemes(question)
        if self._names_unknown_scheme(question, named):
            return RetrievalResult(
                "not_covered", reason=UNKNOWN_SCHEME, scheme_ids=tuple(named), search_terms=terms
            )

        routing_text = self._strip_scheme_words(question, named)
        routing_text, unsupported = self._remove_unsupported(routing_text)
        if unsupported and not self._search_terms(routing_text):
            # Only asked for something we never ingest ("What is the NAV of HDFC Large Cap?").
            return RetrievalResult(
                "not_covered",
                reason=UNSUPPORTED_ATTRIBUTE,
                scheme_ids=tuple(named),
                search_terms=terms,
                unsupported_terms=unsupported,
            )
        topics, topic_scores = self.route_topics(routing_text)
        if not topics:
            return RetrievalResult(
                "not_covered",
                reason=TOPIC_UNPLACED,
                scheme_ids=tuple(named),
                search_terms=terms,
                unsupported_terms=unsupported,
                topic_scores=topic_scores,
            )

        where = self._where(topics, named)
        query_vec = self.embedder.embed_query(question)
        pool = self._store.query(query_vec, top_k=settings.rag_candidate_limit, where=where)
        common: dict[str, Any] = {
            "topics": tuple(topics),
            "scheme_ids": tuple(named),
            "search_terms": terms,
            "unsupported_terms": unsupported,
            "topic_scores": topic_scores,
        }
        if not pool:
            return RetrievalResult("not_covered", reason=TOPIC_MISSING, **common)
        # The router's preferred section first; within a section, best score first.
        order = {t: i for i, t in enumerate(topics)}
        pool = sorted(pool, key=lambda h: (order[h.metadata["section_key"]], -h.score))

        if not named:
            schemes = tuple(
                dict.fromkeys(
                    h.metadata["scheme_id"]
                    for h in pool
                    if h.metadata.get("document_type") != "help_article"
                )
            )
            if len(schemes) > 1:
                return RetrievalResult(
                    "ambiguous_scheme",
                    hits=tuple(pool[:top_k]),
                    candidate_scheme_ids=schemes,
                    **common,
                )

        hits = tuple(pool[:top_k])
        if hits[0].score < self.score_floor:
            return RetrievalResult("not_covered", reason=BELOW_FLOOR, **common)
        return RetrievalResult("answer", hits=hits, **common)

    @staticmethod
    def _where(topics: list[str], named: list[str]) -> dict[str, Any]:
        section = {"section_key": {"$in": topics}}
        if not named:
            return section
        return {
            "$and": [
                section,
                {
                    "$or": [
                        {"scheme_id": {"$in": named}},
                        {"document_type": "help_article"},  # scheme-independent, always eligible
                    ]
                },
            ]
        }
