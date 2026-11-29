#!/usr/bin/env python
"""
calibrate_thresholds.py — pick the retrieval thresholds from the golden set (task 1.14).

Sweeps ``tau_topic`` (the topic router's similarity floor) over the DEV half of
``tests/golden/facts_golden.yaml``, using the real BGE model on the 47 chunks built from the saved
Groww pages. The held-out half is only scored at the chosen value, never used to choose it.

Rule: keep only values that answer **no** out-of-corpus question (100% "not covered"), then take the
one with the most correct in-corpus answers; if several tie, the middle of that plateau (the most
robust to a slightly different wording). Then set the raw chunk-score sanity floor below the lowest
score of a correct dev answer.

    python scripts/calibrate_thresholds.py                    # print the curve and the choice
    python scripts/calibrate_thresholds.py --write-report     # also write Docs/calibration-1.14.md

Re-run whenever the embedding model, the topic descriptors or the golden set change.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from datetime import date
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.core.config import settings  # noqa: E402
from tests.golden.harness import (  # noqa: E402
    Metrics,
    Outcome,
    build_fixture_retriever,
    evaluate,
    load_golden,
    metrics,
    split_of,
)

REPORT = ROOT / "Docs" / "calibration-1.14.md"
TAU_GRID = [round(0.40 + 0.01 * i, 2) for i in range(0, 41)]  # 0.40 .. 0.80
FLOOR_GRID = [round(0.30 + 0.05 * i, 2) for i in range(0, 9)]  # 0.30 .. 0.70


def pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "n/a"


def best_topic_score(o: Outcome) -> float | None:
    return max(o.result.topic_scores.values()) if o.result.topic_scores else None


def choose_tau(curve: dict[float, Metrics]) -> tuple[float, list[float]]:
    safe = [t for t, m in curve.items() if m.wrongly_answered == 0]
    if not safe:
        raise SystemExit("No tau_topic rejects every out-of-corpus dev question: fix descriptors.")
    best = max(curve[t].answer_correct for t in safe)
    plateau = [t for t in safe if curve[t].answer_correct == best]
    return plateau[len(plateau) // 2], plateau


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--write-report", action="store_true")
    args = ap.parse_args()

    golden = load_golden()
    dev, held = split_of(golden, "dev"), split_of(golden, "heldout")
    retriever = build_fixture_retriever()
    retriever.score_floor = 0.0  # isolate tau_topic: the sanity floor is chosen afterwards

    dev_curve: dict[float, Metrics] = {}
    held_curve: dict[float, Metrics] = {}
    for tau in TAU_GRID:
        retriever.topic_threshold = tau
        dev_curve[tau] = metrics(evaluate(retriever, dev))
        held_curve[tau] = metrics(evaluate(retriever, held))
    tau, plateau = choose_tau(dev_curve)

    # Separation of the two classes by the router's best similarity (tau = 0: nothing rejected).
    retriever.topic_threshold = 0.0
    dev0 = evaluate(retriever, dev)
    covered_scores = sorted(
        s for o in dev0 if o.question.expect == "answer" and (s := best_topic_score(o)) is not None
    )
    ooc_scores = sorted(
        s
        for o in dev0
        if o.question.expect == "not_covered"
        and o.question.layer == "retrieval"
        and (s := best_topic_score(o)) is not None
    )

    # Raw chunk-score floor, at the chosen tau.
    retriever.topic_threshold = tau
    retriever.score_floor = 0.0
    chosen_dev = evaluate(retriever, dev)
    right_scores = [
        o.result.hits[0].score for o in chosen_dev if o.question.expect == "answer" and o.correct
    ]
    wrong_ooc = [
        o.result.hits[0].score
        for o in chosen_dev
        if o.result.hits and o.question.expect == "not_covered"
    ]
    floor = max(0.0, math.floor((min(right_scores) - 0.05) * 20) / 20)
    floor_rows = []
    for f in FLOOR_GRID:
        retriever.score_floor = f
        floor_rows.append(
            (f, metrics(evaluate(retriever, dev)), metrics(evaluate(retriever, held)))
        )

    # Final scores at the committed values.
    retriever.topic_threshold, retriever.score_floor = tau, floor
    final_dev_o, final_held_o = evaluate(retriever, dev), evaluate(retriever, held)
    final_dev, final_held = metrics(final_dev_o), metrics(final_held_o)
    comp = metrics(final_dev_o + final_held_o, include_compliance=True)

    # ── Print ───────────────────────────────────────────────────────────────
    print(f"Golden set: {len(golden)} questions ({len(dev)} dev, {len(held)} held-out)\n")
    print("tau_topic   dev answered     dev wrongly answered   held-out answered   held-out wrong")
    for t in TAU_GRID:
        d, h = dev_curve[t], held_curve[t]
        mark = "  <== chosen" if t == tau else ""
        print(
            f"  {t:.2f}     {pct(d.answer_correct, d.answer_total):15s}  "
            f"{d.wrongly_answered:>3} of {d.not_covered_total:<3}            "
            f"{pct(h.answer_correct, h.answer_total):15s}  {h.wrongly_answered:>3} of {h.not_covered_total}{mark}"
        )
    print(f"\nChosen tau_topic = {tau:.2f} (safe plateau {plateau[0]:.2f}-{plateau[-1]:.2f})")
    if covered_scores and ooc_scores:
        print(
            f"Router similarity, dev: in-corpus min {covered_scores[0]:.3f}, "
            f"out-of-corpus max {ooc_scores[-1]:.3f}"
        )
    print(
        f"Chunk score, dev: correct answers min {min(right_scores):.3f}; "
        f"not-covered questions that reached a chunk reach {max(wrong_ooc, default=0):.3f}"
    )
    print(f"Chosen chunk-score floor = {floor:.2f}")
    print(
        f"\nAt tau={tau:.2f}, floor={floor:.2f}:"
        f"\n  dev      answered {pct(final_dev.answer_correct, final_dev.answer_total)}, "
        f"not covered {pct(final_dev.not_covered_total - final_dev.wrongly_answered, final_dev.not_covered_total)}, "
        f"ambiguous {pct(final_dev.ambiguous_caught, final_dev.ambiguous_total)}, "
        f"pairs {pct(final_dev.pairs_consistent, final_dev.pairs_total)}"
        f"\n  held-out answered {pct(final_held.answer_correct, final_held.answer_total)}, "
        f"not covered {pct(final_held.not_covered_total - final_held.wrongly_answered, final_held.not_covered_total)}, "
        f"ambiguous {pct(final_held.ambiguous_caught, final_held.ambiguous_total)}, "
        f"pairs {pct(final_held.pairs_consistent, final_held.pairs_total)}"
    )
    print("\nMisses at the chosen values:")
    for label, outs in (("dev", final_dev_o), ("held-out", final_held_o)):
        for o in outs:
            if not o.correct:
                got = o.top_chunk or o.result.reason or o.result.status
                print(
                    f"  [{label}] {o.question.id} {o.question.group:15s} {o.question.layer:10s} "
                    f"expect {o.question.expect:16s} got {o.result.status}/{got}  {o.question.question!r}"
                )

    if args.write_report:
        REPORT.write_text(
            render_report(
                tau, plateau, floor, dev_curve, held_curve, floor_rows,
                final_dev, final_held, comp, covered_scores, ooc_scores, right_scores, wrong_ooc,
                final_dev_o + final_held_o, len(dev), len(held),
            ),
            encoding="utf-8",
        )  # fmt: skip
        print(f"\nReport written to {REPORT.relative_to(ROOT)}")
    drift = (tau, floor) != (settings.rag_topic_threshold, settings.rag_score_threshold)
    if drift:
        print(
            f"\nNOTE: config has tau_topic={settings.rag_topic_threshold}, "
            f"rag_score_threshold={settings.rag_score_threshold}; the chosen values differ."
        )
    return 0


def render_report(
    tau, plateau, floor, dev_curve, held_curve, floor_rows, fdev, fheld, comp,
    covered, ooc, right, wrong_ooc, outcomes, n_dev, n_held,
):  # fmt: skip
    L = [
        "# Retrieval threshold calibration (task 1.14)",
        "",
        f"Generated by `python scripts/calibrate_thresholds.py --write-report` on {date.today().isoformat()}.",
        "Model: BGE `bge-base-en-v1.5` (quantised ONNX, pinned revision). Corpus: the 47 chunks built from the "
        "saved Groww pages in `tests/fixtures/groww`. Questions: `tests/golden/facts_golden.yaml` "
        f"({n_dev} dev, {n_held} held-out). Re-run after any change to the model, the descriptors or the golden set.",
        "",
        "## Decision",
        "",
        f"- **`rag_topic_threshold` (tau_topic) = {tau:.2f}.** Safe plateau on dev: {plateau[0]:.2f} to {plateau[-1]:.2f}; "
        "the value is the middle of it.",
        f"- **`rag_score_threshold` (raw chunk-score sanity floor) = {floor:.2f}.** Five hundredths below the lowest "
        f"score of a correct dev answer ({min(right):.3f}). It is a backstop only; the router decides scope.",
        "",
        "Rule: keep only tau values that answer none of the out-of-corpus dev questions (100% not covered), then "
        "take the most correct in-corpus answers, then the middle of any tie. Chosen on the **dev half only**; the "
        "held-out half is scored at the chosen value and was never used to choose it. Advice questions "
        "(`layer: compliance`) are excluded from the gate: refusing them is the Compliance Agent's job (Phase 3).",
        "",
        "## Result at the committed values",
        "",
        "| | Dev | Held-out |",
        "|---|---|---|",
        f"| In-corpus questions answered with the right chunk first | {pct(fdev.answer_correct, fdev.answer_total)} | {pct(fheld.answer_correct, fheld.answer_total)} |",
        f"| Out-of-corpus questions returned as not covered | {pct(fdev.not_covered_total - fdev.wrongly_answered, fdev.not_covered_total)} | {pct(fheld.not_covered_total - fheld.wrongly_answered, fheld.not_covered_total)} |",
        f"| Ambiguous (no scheme named) caught | {pct(fdev.ambiguous_caught, fdev.ambiguous_total)} | {pct(fheld.ambiguous_caught, fheld.ambiguous_total)} |",
        f"| Paraphrase pairs that return the same right chunk | {pct(fdev.pairs_consistent, fdev.pairs_total)} | {pct(fheld.pairs_consistent, fheld.pairs_total)} |",
        "",
        f"Including the advice questions, not-covered is {pct(comp.not_covered_total - comp.wrongly_answered, comp.not_covered_total)}.",
        "",
        "### Misses",
        "",
        "| Split | Id | Group | Expected | Got | Question |",
        "|---|---|---|---|---|---|",
    ]
    for o in outcomes:
        if not o.correct:
            got = f"{o.result.status}" + (
                f" ({o.top_chunk or o.result.reason})" if o.top_chunk or o.result.reason else ""
            )
            L.append(
                f"| {o.question.split} | {o.question.id} | {o.question.group} | {o.question.expect} | {got} | {o.question.question} |"
            )
    L += [
        "",
        "## tau_topic curve",
        "",
        "`wrong` is the number of not-covered questions that were answered. The chunk-score floor is off in this sweep.",
        "",
        "| tau_topic | Dev answered | Dev wrong | Held-out answered | Held-out wrong |",
        "|---|---|---|---|---|",
    ]
    for t in dev_curve:
        d, h = dev_curve[t], held_curve[t]
        mark = " **(chosen)**" if t == tau else ""
        L.append(
            f"| {t:.2f}{mark} | {pct(d.answer_correct, d.answer_total)} | {d.wrongly_answered} of {d.not_covered_total} | "
            f"{pct(h.answer_correct, h.answer_total)} | {h.wrongly_answered} of {h.not_covered_total} |"
        )
    L += [
        "",
        "## Why the router floor and not the chunk score",
        "",
        f"- Router similarity (dev): lowest in-corpus question {covered[0]:.3f}, highest out-of-corpus question that reached routing {ooc[-1]:.3f}."
        if covered and ooc
        else "",
        f"- Raw chunk score (dev): lowest correct answer {min(right):.3f}; not-covered questions that still reached a chunk "
        f"score up to {max(wrong_ooc, default=0):.3f}. A floor high enough to stop them would also reject valid answers, "
        "so the chunk score stays a low sanity floor (plan 1.14).",
        "",
        "### Chunk-score floor sweep (at the chosen tau_topic)",
        "",
        "| Floor | Dev answered | Dev wrong | Held-out answered | Held-out wrong |",
        "|---|---|---|---|---|",
    ]
    for f, d, h in floor_rows:
        mark = " **(~chosen)**" if abs(f - floor) < 0.026 and f <= floor else ""
        L.append(
            f"| {f:.2f}{mark} | {pct(d.answer_correct, d.answer_total)} | {d.wrongly_answered} | "
            f"{pct(h.answer_correct, h.answer_total)} | {h.wrongly_answered} |"
        )
    L.append("")
    return "\n".join(x for x in L if x is not None)


if __name__ == "__main__":
    sys.exit(main())
