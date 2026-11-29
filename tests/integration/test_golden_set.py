"""
Golden question set (task 1.13) and the calibrated thresholds (task 1.14).

Two layers:

* the shape of ``tests/golden/facts_golden.yaml`` — counts the plan requires, every
  (scheme, section) in both halves, valid chunk ids — checked without a model;
* the shipped thresholds scored on both halves with the real BGE model (skipped when it is not
  cached). The held-out half is only scored here; nothing is tuned on it.

If a held-out check fails after a descriptor edit, do not edit the question: see the note in
the golden file.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from src.core.config import settings
from src.core.registry import SourceRegistry
from src.core.retriever import RetrievalResult
from src.core.vector_store import Hit
from src.ingestion.sections import SECTION_KEYS
from tests.golden.harness import (
    Outcome,
    build_fixture_retriever,
    evaluate,
    judge,
    load_golden,
    metrics,
    split_of,
)

GOLDEN = load_golden()
REGISTRY = SourceRegistry(path=Path("config/source_registry.yaml"))
SCHEMES = [s.scheme_id for s in REGISTRY.active_schemes()]
RETRIEVAL = [q for q in GOLDEN if q.layer == "retrieval"]


# ── The golden file itself ───────────────────────────────────────────────────


def test_ids_and_questions_are_unique():
    assert len({q.id for q in GOLDEN}) == len(GOLDEN)
    assert len({q.question.lower() for q in GOLDEN}) == len(GOLDEN)


def test_plan_minimums_hold_in_both_halves():
    assert len(GOLDEN) >= 40
    for split in ("dev", "heldout"):
        qs = split_of(GOLDEN, split)  # type: ignore[arg-type]
        groups = Counter(q.group for q in qs)
        assert groups["out_of_corpus"] >= 10, split
        assert Counter(q.expect for q in qs)["ambiguous_scheme"] >= 5
        assert groups["hinglish"] >= 4
        assert groups["paraphrase_pair"] >= 6  # three pairs
    total = Counter(q.group for q in GOLDEN)
    assert total["out_of_corpus"] >= 10
    assert total["ambiguous"] >= 5
    assert total["paraphrase_pair"] >= 10  # five or more pairs


def test_every_chunk_id_names_a_real_scheme_and_section():
    help_ids = {s.scheme_id for s in REGISTRY.active_sources()} - set(SCHEMES)
    for q in GOLDEN:
        for chunk in q.chunks:
            scheme, _, section = chunk.partition("/")
            assert scheme in SCHEMES or scheme in help_ids, (q.id, chunk)
            assert section in SECTION_KEYS, (q.id, chunk)
        assert bool(q.chunks) == (q.expect == "answer"), q.id


def test_every_scheme_and_section_is_asked_in_both_halves():
    for split in ("dev", "heldout"):
        asked = {c for q in split_of(GOLDEN, split) for c in q.chunks}  # type: ignore[arg-type]
        for scheme in SCHEMES:
            sections = {c.split("/")[1] for c in asked if c.startswith(scheme + "/")}
            assert {
                "expense_ratio",
                "exit_load",
                "riskometer",
                "benchmark",
                "fund_manager",
            } <= sections, (
                split,
                scheme,
            )
            if scheme != "hdfc-gold-etf-fof":
                assert {"minimum_sip", "minimum_lumpsum"} <= sections, (split, scheme)
        assert any(c == "hdfc-elss/elss_lock_in" for c in asked), split
        assert any(c.endswith("/statement_download") for c in asked), split


def test_pairs_have_two_members_in_one_split_with_one_answer():
    pairs: dict[str, list] = {}
    for q in GOLDEN:
        if q.pair:
            pairs.setdefault(q.pair, []).append(q)
    assert len(pairs) >= 5
    for name, members in pairs.items():
        assert len(members) == 2, name
        assert len({m.split for m in members}) == 1, name
        assert members[0].chunks == members[1].chunks, name


def test_advice_questions_are_marked_compliance():
    advice = [q for q in GOLDEN if q.group == "advice"]
    assert len(advice) >= 4 and all(q.layer == "compliance" for q in advice)


# ── The scoring helpers ──────────────────────────────────────────────────────


def _result(status, top=None):
    hits = ()
    if top:
        scheme, _, section = top.partition("/")
        hits = (Hit("id", "text", 0.9, {"scheme_id": scheme, "section_key": section}),)
    return RetrievalResult(status, hits=hits)


def test_judge_answer_needs_the_right_first_chunk():
    q = next(q for q in GOLDEN if q.expect == "answer")
    assert judge(q, _result("answer", q.chunks[0]))
    assert not judge(q, _result("answer", "hdfc-mid-cap/exit_load"))
    assert not judge(q, _result("not_covered"))


def test_judge_not_covered_and_ambiguous():
    nc = next(q for q in GOLDEN if q.expect == "not_covered")
    amb = next(q for q in GOLDEN if q.expect == "ambiguous_scheme")
    assert judge(nc, _result("not_covered")) and not judge(nc, _result("answer", "a/b"))
    assert judge(amb, _result("ambiguous_scheme")) and not judge(amb, _result("not_covered"))


def test_metrics_ignore_compliance_unless_asked():
    advice = next(q for q in GOLDEN if q.layer == "compliance")
    outcomes = [Outcome(advice, _result("answer", "a/b"), False)]
    assert metrics(outcomes).not_covered_total == 0
    assert metrics(outcomes, include_compliance=True).wrongly_answered == 1


# ── The shipped thresholds, real model ───────────────────────────────────────


def _model_cached() -> bool:
    root = Path(settings.embedding_cache_dir) / "models--Qdrant--bge-base-en-v1.5-onnx-Q"
    return (root / "snapshots" / settings.embedding_model_revision).exists()


real_model = pytest.mark.skipif(not _model_cached(), reason="BGE model not cached")


@pytest.fixture(scope="module")
def scored():
    retriever = build_fixture_retriever(REGISTRY)
    assert retriever.topic_threshold == settings.rag_topic_threshold
    assert retriever.score_floor == settings.rag_score_threshold
    return retriever, evaluate(retriever, GOLDEN)


@real_model
@pytest.mark.parametrize("split", ["dev", "heldout"])
def test_no_out_of_corpus_question_is_answered(scored, split):
    _, outcomes = scored
    m = metrics(o for o in outcomes if o.question.split == split)
    assert m.not_covered_total >= 10
    assert m.wrongly_answered == 0, [
        o.question.question
        for o in outcomes
        if o.question.split == split
        and o.question.layer == "retrieval"
        and o.question.expect == "not_covered"
        and o.result.status == "answer"
    ]


@real_model
@pytest.mark.parametrize("split", ["dev", "heldout"])
def test_ambiguous_questions_ask_which_scheme(scored, split):
    _, outcomes = scored
    m = metrics(o for o in outcomes if o.question.split == split)
    assert m.ambiguous_caught == m.ambiguous_total


@real_model
def test_in_corpus_answer_rate_on_the_held_out_half(scored):
    """Measured 2026-11-29: 90% held-out. A floor under that, so a regression is noticed."""
    _, outcomes = scored
    m = metrics(o for o in outcomes if o.question.split == "heldout")
    assert m.answer_rate >= 0.85, m


@real_model
def test_in_corpus_answer_rate_on_the_dev_half(scored):
    _, outcomes = scored
    m = metrics(o for o in outcomes if o.question.split == "dev")
    assert m.answer_rate >= 0.90, m


@real_model
def test_the_chosen_threshold_sits_inside_a_safe_plateau(scored):
    """100% not covered must hold for a small move either way, not on one lucky value."""
    retriever, _ = scored
    original = retriever.topic_threshold
    try:
        for delta in (-0.02, 0.02):
            retriever.topic_threshold = original + delta
            m = metrics(evaluate(retriever, RETRIEVAL))
            assert m.wrongly_answered == 0, (delta, m)
    finally:
        retriever.topic_threshold = original
