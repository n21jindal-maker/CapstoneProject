#!/usr/bin/env python
"""
ask_retriever.py — try the retriever on the real corpus (chroma_db / groww_corpus).

    python scripts/ask_retriever.py "What's the expense ratio of HDFC large cap?"
    python scripts/ask_retriever.py            # reads one question per line from stdin

Prints the status, why, the routed section(s), and the top chunks with scores.
Read-only: nothing is written to the vector store.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.retriever import Retriever  # noqa: E402
from src.core.vector_store import vector_store  # noqa: E402


def show(retriever: Retriever, question: str) -> None:
    r = retriever.retrieve(question)
    print(f"\nQ: {question}")
    print(f"   status={r.status}" + (f"  reason={r.reason}" if r.reason else ""))
    if r.scheme_ids:
        print(f"   schemes named : {', '.join(r.scheme_ids)}")
    if r.topics:
        print(f"   routed section: {', '.join(r.topics)}")
    if r.unsupported_terms:
        print(f"   not in corpus : {', '.join(r.unsupported_terms)}")
    if r.candidate_scheme_ids:
        print(f"   which scheme? : {', '.join(r.candidate_scheme_ids)}")
    if r.status == "not_covered":
        print(f"   search terms  : {', '.join(r.search_terms)}")
    for h in r.hits:
        m = h.metadata
        print(f"   {h.score:.3f}  {m['scheme_id']}/{m['section_key']}  {h.text[:90]!r}")


def main() -> int:
    retriever = Retriever(vector_store)
    questions = sys.argv[1:] or [ln.strip() for ln in sys.stdin if ln.strip()]
    for q in questions:
        show(retriever, q)
    return 0


if __name__ == "__main__":
    sys.exit(main())
