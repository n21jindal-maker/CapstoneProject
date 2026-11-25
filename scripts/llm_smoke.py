#!/usr/bin/env python
"""
llm_smoke.py — One live call to the configured LLM, plus the local embedding model.

Closes the Phase 0 criterion "LLM client returns a response for a test prompt".
Requires GEMINI_API_KEY (or OPENAI_API_KEY) in .env:
    python scripts/llm_smoke.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.config import settings
from src.core.embedder import get_embedder
from src.core.llm import llm_client


async def main() -> int:
    if not (settings.gemini_api_key or settings.openai_api_key):
        print("No API key configured — set GEMINI_API_KEY in .env first.")
        return 2
    resp = await llm_client.generate("Reply with the single word: ok", temperature=0.0)
    print(f"generate: model={resp.model} latency_ms={resp.latency_ms} text={resp.text.strip()!r}")
    vec = get_embedder().embed_query("expense ratio")
    print(f"embed: model={settings.embedding_model} dimensions={len(vec)}")
    if len(vec) != settings.embedding_dimensions:
        print(f"FAIL: expected {settings.embedding_dimensions} dimensions")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
