#!/usr/bin/env python
"""
ask_facts.py — ask the Facts answer generator a question against the real corpus.

    python scripts/ask_facts.py "What's the expense ratio of HDFC large cap?"
    python scripts/ask_facts.py            # one question per line from stdin

Uses the configured chat model (LLM_PROVIDER=openai + OPENAI_API_KEY for gpt-oss-120b). With no
key it runs on the mock provider, which the generator never trusts, so every answer is the
extractive fallback: the retrieved chunk's text plus its citation. Read-only.

Shows where each answer came from (model, cache, or extractive and why), the tokens it cost and
today's usage against the daily limits.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.answer_generator import FactsAnswerGenerator, FactsUnavailable  # noqa: E402
from src.core.config import settings  # noqa: E402
from src.core.llm import llm_client  # noqa: E402
from src.core.rate_limit import get_limiter  # noqa: E402
from src.core.retriever import Retriever  # noqa: E402
from src.core.vector_store import vector_store  # noqa: E402


async def main() -> int:
    generator = FactsAnswerGenerator(Retriever(vector_store))
    questions = sys.argv[1:] or [ln.strip() for ln in sys.stdin if ln.strip()]
    model = {"gemini": settings.llm_model, "openai": settings.openai_llm_model}.get(
        llm_client.provider_name, "mock (answers are extractive)"
    )
    print(f"chat provider: {llm_client.provider_name}   model: {model}")
    for q in questions:
        print(f"\nQ: {q}")
        try:
            a = await generator.answer(q)
        except FactsUnavailable as exc:
            print(f"   FACTS UNAVAILABLE: {exc}")
            continue
        if a.status == "answered":
            how = a.source + (f" ({a.fallback_reason})" if a.fallback_reason else "")
            print(f"   answered via {how}, {a.tokens_used} tokens")
            for line in a.render().splitlines():
                print(f"   {line}")
        elif a.status == "ambiguous_scheme":
            print(f"   which scheme? one of: {', '.join(a.candidate_scheme_ids)}")
        else:
            print(f"   not covered ({a.reason}); search terms: {', '.join(a.search_terms)}")
    usage = get_limiter().usage_today
    lim = get_limiter().limits
    print(
        f"\ntoday's chat-model usage: {usage['requests']}/{lim.rpd} requests, "
        f"{usage['tokens']}/{lim.tpd} tokens"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
