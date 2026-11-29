#!/usr/bin/env python
"""
run_ingestion.py — run the ingestion pipeline once against the live Groww pages.

Fetches every active source in config/source_registry.yaml (1 request/second, robots.txt
honoured), parses, chunks, embeds with the local BGE model and stores the result in the
real vector store (CHROMA_PERSIST_DIR / CHROMA_COLLECTION_NAME) and the SQL ``corpus_chunk``
table.  Run it again to see the diff-based path: unchanged pages make no embedding calls.

    python scripts/run_ingestion.py [--trigger scheduled|manual|catch_up]
Prerequisite: python scripts/setup_db.py   (migrations applied)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.config import settings  # noqa: E402
from src.core.db import AsyncSessionLocal  # noqa: E402
from src.core.embedder import get_embedder  # noqa: E402
from src.core.registry import SourceRegistry  # noqa: E402
from src.core.runs import PipelineBusy  # noqa: E402
from src.core.vector_store import vector_store  # noqa: E402
from src.ingestion.fetcher import PageFetcher  # noqa: E402
from src.ingestion.pipeline import run_ingestion  # noqa: E402


async def main(trigger: str, actor: str) -> int:
    registry = SourceRegistry()
    async with PageFetcher() as fetcher, AsyncSessionLocal() as session:
        try:
            result = await run_ingestion(
                session,
                registry=registry,
                fetcher=fetcher,
                embedder=get_embedder(),
                store=vector_store,
                trigger=trigger,  # type: ignore[arg-type]
                actor=actor,
            )
        except PipelineBusy:
            print("Another ingestion run holds the lock.")
            return 2

    print(f"\nRun {result.run_id}: {result.status}")
    for o in result.outcomes:
        extra = f"  {o.code}: {o.detail}" if o.code else ""
        print(
            f"  {o.scheme_id:32s} {o.status:14s} +{o.added} ~{o.changed} ={o.unchanged} -{o.removed}{extra}"
        )
    print(json.dumps(result.summary, indent=2))
    print(
        f"\nVector store: {settings.chroma_persist_dir} / {settings.chroma_collection_name}"
        f" -> {vector_store.count()} chunks"
    )
    return 0 if result.status != "failed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--trigger", choices=["scheduled", "manual", "catch_up"], default="manual")
    parser.add_argument("--actor", default="scripts/run_ingestion.py")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.trigger, args.actor)))
