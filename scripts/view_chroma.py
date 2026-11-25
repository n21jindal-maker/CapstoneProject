#!/usr/bin/env python
"""
view_chroma.py — read-only view of the chunks and embeddings stored in ChromaDB.

Does not load the embedding model and never writes to the collection.

    python scripts/view_chroma.py                       # all chunks, first 10 values of each vector
    python scripts/view_chroma.py --values 768          # print entire vectors
    python scripts/view_chroma.py --scheme hdfc-elss    # one scheme
Also writes a plain-text file with the FULL vectors (default data/chroma_view.txt).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import chromadb

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--persist-dir", default=str(ROOT / "chroma_db"))
    ap.add_argument("--collection", default="groww_corpus")
    ap.add_argument("--values", type=int, default=10, help="vector values to show on screen")
    ap.add_argument("--scheme", help="only this scheme_id")
    ap.add_argument("--out", default=str(ROOT / "data" / "chroma_view.txt"))
    args = ap.parse_args()

    col = chromadb.PersistentClient(path=args.persist_dir).get_collection(args.collection)
    res = col.get(
        where={"scheme_id": args.scheme} if args.scheme else None,
        include=["documents", "metadatas", "embeddings"],
    )
    order = sorted(
        range(len(res["ids"])),
        key=lambda i: (res["metadatas"][i]["scheme_id"], res["metadatas"][i]["section_key"]),
    )
    header = (
        f"ChromaDB {args.persist_dir} / {args.collection}: {len(order)} of {col.count()} chunks\n"
        f"collection metadata: {col.metadata}\n"
    )
    print(header)

    full: list[str] = [header]
    for n, i in enumerate(order, 1):
        m, vec = res["metadatas"][i], [float(x) for x in res["embeddings"][i]]
        block = (
            f"[{n:02d}] chunk_id={res['ids'][i]}\n"
            f"     scheme={m['scheme_id']}  section={m['section_key']}  type={m['document_type']}\n"
            f"     fetched_on={m['fetched_on']}  as_of={m.get('as_of', '-')}  hash={m['content_hash'][:12]}...\n"
            f"     source={m['source_url']}\n"
            f"     text: {res['documents'][i]}\n"
        )
        shown = ", ".join(f"{x:+.5f}" for x in vec[: args.values])
        more = f", ... ({len(vec) - args.values} more)" if args.values < len(vec) else ""
        print(block + f"     embedding[{len(vec)}]: [{shown}{more}]\n")
        full.append(block + f"     embedding[{len(vec)}]: [{', '.join(f'{x:.6f}' for x in vec)}]\n")

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("\n".join(full), encoding="utf-8")
    print(f"Full vectors for every chunk written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
