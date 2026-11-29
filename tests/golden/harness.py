"""
harness.py — load and score the golden question set (tasks 1.13, 1.14).

Used by ``scripts/calibrate_thresholds.py`` (picks the thresholds) and
``tests/integration/test_golden_set.py`` (guards them). The corpus is the 47 chunks built from the
saved Groww pages in ``tests/fixtures/groww``, embedded with the real BGE model, so a run is
reproducible and needs no network.

Scoring, per question (``Outcome.correct``):

    expect answer             status "answer" and the first chunk is one of ``chunks``
    expect not_covered        status "not_covered"
    expect ambiguous_scheme   status "ambiguous_scheme"

Questions with ``layer: compliance`` (investment advice) are scored but never gate calibration:
refusing advice belongs to the Compliance Agent (Phase 3), not to retrieval.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml

from src.core.embedder import Embedder, FastEmbedEmbedder, ModelIdentity
from src.core.registry import SourceRegistry
from src.core.retriever import RetrievalResult, Retriever
from src.core.vector_store import VectorStore
from src.ingestion.chunker import ChunkedSource, chunk_source
from src.ingestion.embedding import embed_and_store
from src.ingestion.fetcher import FetchedPage

ROOT = Path(__file__).resolve().parent.parent.parent
GOLDEN_PATH = ROOT / "tests" / "golden" / "facts_golden.yaml"
FIXTURES = ROOT / "tests" / "fixtures" / "groww"
FIXTURE_FOR = {
    "hdfc-large-cap": "hdfc-large-cap",
    "hdfc-mid-cap": "hdfc-mid-cap",
    "hdfc-small-cap": "hdfc-small-cap",
    "hdfc-elss": "hdfc-elss",
    "hdfc-gold-etf-fof": "hdfc-gold-etf-fof",
    "groww-help-elss-tax-statement": "help-elss-tax-statement",
    "groww-help-cas": "help-cas",
}

Split = Literal["dev", "heldout"]
Expect = Literal["answer", "not_covered", "ambiguous_scheme"]


@dataclass(frozen=True)
class GoldenQuestion:
    id: str
    split: Split
    group: str
    layer: str
    question: str
    expect: Expect
    chunks: tuple[str, ...] = ()
    reason: str | None = None
    pair: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class Outcome:
    question: GoldenQuestion
    result: RetrievalResult
    correct: bool

    @property
    def top_chunk(self) -> str | None:
        if not self.result.hits:
            return None
        m = self.result.hits[0].metadata
        return f"{m['scheme_id']}/{m['section_key']}"


def load_golden(path: Path = GOLDEN_PATH) -> list[GoldenQuestion]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [
        GoldenQuestion(
            id=r["id"],
            split=r["split"],
            group=r["group"],
            layer=r.get("layer", "retrieval"),
            question=r["question"],
            expect=r["expect"],
            chunks=tuple(r.get("chunks", ())),
            reason=r.get("reason"),
            pair=r.get("pair"),
            note=r.get("note"),
        )
        for r in raw
    ]


class CachingEmbedder:
    """Memoises query vectors: a threshold sweep asks the same questions many times."""

    def __init__(self, inner: Embedder) -> None:
        self._inner = inner
        self._queries: dict[str, list[float]] = {}

    @property
    def identity(self) -> ModelIdentity:
        return self._inner.identity

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return self._inner.embed_passages(texts)

    def embed_query(self, text: str) -> list[float]:
        if text not in self._queries:
            self._queries[text] = self._inner.embed_query(text)
        return self._queries[text]


def build_fixture_retriever(
    registry: SourceRegistry | None = None, embedder: Embedder | None = None
) -> Retriever:
    """A retriever over the 47 chunks of the saved Groww pages, embedded with the real model."""
    registry = registry or SourceRegistry(path=ROOT / "config" / "source_registry.yaml")
    embedder = CachingEmbedder(embedder or FastEmbedEmbedder(local_files_only=True))
    chunks = []
    for source in registry.active_sources():
        data = json.loads((FIXTURES / f"{FIXTURE_FOR[source.scheme_id]}.json").read_text("utf-8"))
        html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(data)}</script></html>"
        )
        page = FetchedPage(
            source.scheme_id, source.source_url, source.source_url, 200, "text/html", html,
            datetime(2026, 11, 25, tzinfo=UTC),
        )  # fmt: skip
        result = chunk_source(source, page)
        assert isinstance(result, ChunkedSource)
        chunks.extend(result.chunks)
    store = VectorStore.in_memory("golden_corpus")
    asyncio.run(embed_and_store(chunks, embedder, store))
    return Retriever(store, embedder, registry)


def judge(q: GoldenQuestion, result: RetrievalResult) -> bool:
    if q.expect == "answer":
        if result.status != "answer" or not result.hits:
            return False
        m = result.hits[0].metadata
        return f"{m['scheme_id']}/{m['section_key']}" in q.chunks
    return result.status == q.expect


def evaluate(retriever: Retriever, questions: Iterable[GoldenQuestion]) -> list[Outcome]:
    out = []
    for q in questions:
        result = retriever.retrieve(q.question)
        out.append(Outcome(q, result, judge(q, result)))
    return out


# ── Metrics ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Metrics:
    answer_correct: int  # in-corpus questions answered with the right chunk first
    answer_total: int
    wrongly_answered: int  # not-covered questions that got an answer (must be 0)
    not_covered_total: int
    ambiguous_caught: int
    ambiguous_total: int
    pairs_consistent: int  # paraphrase pairs whose two members return the same chunk
    pairs_total: int

    @property
    def answer_rate(self) -> float:
        return self.answer_correct / self.answer_total if self.answer_total else 1.0

    @property
    def not_covered_rate(self) -> float:
        done = self.not_covered_total - self.wrongly_answered
        return done / self.not_covered_total if self.not_covered_total else 1.0


def metrics(outcomes: Iterable[Outcome], *, include_compliance: bool = False) -> Metrics:
    rows = [o for o in outcomes if include_compliance or o.question.layer == "retrieval"]
    ans = [o for o in rows if o.question.expect == "answer"]
    nc = [o for o in rows if o.question.expect == "not_covered"]
    amb = [o for o in rows if o.question.expect == "ambiguous_scheme"]
    pairs: dict[str, list[Outcome]] = {}
    for o in rows:
        if o.question.pair:
            pairs.setdefault(o.question.pair, []).append(o)
    consistent = sum(
        1
        for ms in pairs.values()
        if len({m.top_chunk for m in ms}) == 1 and all(m.correct for m in ms)
    )
    return Metrics(
        answer_correct=sum(o.correct for o in ans),
        answer_total=len(ans),
        wrongly_answered=sum(o.result.status == "answer" for o in nc),
        not_covered_total=len(nc),
        ambiguous_caught=sum(o.correct for o in amb),
        ambiguous_total=len(amb),
        pairs_consistent=consistent,
        pairs_total=len(pairs),
    )


def split_of(questions: Iterable[GoldenQuestion], split: Split) -> list[GoldenQuestion]:
    return [q for q in questions if q.split == split]
