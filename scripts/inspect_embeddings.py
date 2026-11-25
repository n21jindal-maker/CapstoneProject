#!/usr/bin/env python
"""
inspect_embeddings.py — see what task 1.3 puts into ChromaDB.

Builds the 47 chunks from the saved spike pages (tests/fixtures/groww), embeds them with
the real BGE model through ``embed_and_store`` and stores them in a **separate demo
collection** (default ./data/chroma_demo), so the real ``groww_corpus`` stays untouched
until the orchestrator (task 1.5) owns it.  It then reads the vectors back out of Chroma
and prints them, dumps every full vector to JSON, and runs a few sample queries.

    python scripts/inspect_embeddings.py                 # summary + first 8 values per chunk
    python scripts/inspect_embeddings.py --values 768    # print whole vectors
    python scripts/inspect_embeddings.py --read-only --persist-dir ./chroma_db --collection groww_corpus
        # print what is already stored (the real corpus); builds and writes nothing
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.core.embedder import get_embedder  # noqa: E402
from src.core.registry import SourceRegistry  # noqa: E402
from src.core.vector_store import VectorStore  # noqa: E402
from src.ingestion.chunker import ChunkedSource, chunk_source  # noqa: E402
from src.ingestion.embedding import embed_and_store  # noqa: E402
from src.ingestion.fetcher import FetchedPage  # noqa: E402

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
QUERIES = [
    "What is the exit load of HDFC Mid Cap?",
    "What is the lock-in period for the ELSS fund?",
    "How do I download my capital gains statement?",
]


def build_chunks(registry: SourceRegistry):
    chunks = []
    for source in registry.active_sources():
        name = FIXTURE_FOR.get(source.scheme_id)
        if name is None:
            continue
        data = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
        html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'
        page = FetchedPage(
            scheme_id=source.scheme_id,
            source_url=source.source_url,
            final_url=source.source_url,
            status_code=200,
            content_type="text/html",
            html=html,
            fetched_at=datetime.now(UTC),
        )
        result = chunk_source(source, page)
        if isinstance(result, ChunkedSource):
            chunks.extend(result.chunks)
        else:
            print(f"! {source.scheme_id}: parse failed ({result.detail})")
    return chunks


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--persist-dir", default=str(ROOT / "data" / "chroma_demo"))
    ap.add_argument("--collection", default="demo_corpus")
    ap.add_argument("--values", type=int, default=8, help="vector values to print per chunk")
    ap.add_argument(
        "--read-only", action="store_true", help="only read the collection; never build or write"
    )
    ap.add_argument("--dump", default=str(ROOT / "data" / "embeddings_dump.json"))
    args = ap.parse_args()

    embedder = get_embedder()
    store = VectorStore(persist_dir=args.persist_dir, collection_name=args.collection)
    if not args.read_only:
        registry = SourceRegistry(path=ROOT / "config" / "source_registry.yaml")
        chunks = build_chunks(registry)
        print(f"Built {len(chunks)} chunks. Loading BGE model and embedding (about 15 s)...")
        await embed_and_store(chunks, embedder, store)

    # Read everything back out of Chroma, exactly as stored.
    col = store.collection
    res = col.get(include=["documents", "metadatas", "embeddings"])
    print(f"\nChromaDB  path={args.persist_dir}  collection={args.collection}  count={col.count()}")
    print(f"Collection metadata: {col.metadata}\n")

    rows = []
    order = sorted(
        range(len(res["ids"])),
        key=lambda i: (res["metadatas"][i]["scheme_id"], res["metadatas"][i]["section_key"]),
    )
    for n, i in enumerate(order, 1):
        meta, vec = res["metadatas"][i], [float(x) for x in res["embeddings"][i]]
        norm = math.sqrt(sum(x * x for x in vec))
        shown = ", ".join(f"{x:+.4f}" for x in vec[: args.values])
        print(f"[{n:02d}] {meta['scheme_id']} / {meta['section_key']}  (id {res['ids'][i]})")
        print(f"     text   : {res['documents'][i][:110]!r}")
        print(
            f"     vector : dim={len(vec)} norm={norm:.4f} [{shown}{', ...' if args.values < len(vec) else ''}]"
        )
        rows.append(
            {
                "chunk_id": res["ids"][i],
                "metadata": meta,
                "text": res["documents"][i],
                "embedding": vec,
            }
        )

    Path(args.dump).parent.mkdir(parents=True, exist_ok=True)
    Path(args.dump).write_text(json.dumps(rows), encoding="utf-8")
    print(f"\nFull 768-d vectors for all chunks written to {args.dump}")

    print("\nSample queries (query path adds the BGE instruction; cosine similarity):")
    for q in QUERIES:
        print(f"\n  Q: {q}")
        for hit in store.query(embedder.embed_query(q), top_k=3):
            print(
                f"     {hit.score:.3f}  {hit.metadata['scheme_id']}/{hit.metadata['section_key']}"
                f"  {hit.text[:70]!r}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
