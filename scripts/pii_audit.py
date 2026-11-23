#!/usr/bin/env python
"""
pii_audit.py — Fail if any store or log contains a raw PII value.

    python scripts/pii_audit.py                      # metadata store, vector store, logs/
    python scripts/pii_audit.py --skip-vector-store

Exit code 0 = clean, 1 = PII found. Prints locations and PII types only, never values.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.config import settings
from src.core.pii_audit import run_audit
from src.core.vector_store import VectorStore


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--database-url", default=settings.database_url)
    parser.add_argument("--chroma-dir", default=settings.chroma_persist_dir)
    parser.add_argument("--log-dir", default="logs")
    parser.add_argument("--skip-vector-store", action="store_true")
    args = parser.parse_args()

    store = None
    if not args.skip_vector_store and Path(args.chroma_dir).exists():
        store = VectorStore(persist_dir=args.chroma_dir)

    report = run_audit(args.database_url, store, Path(args.log_dir))
    print(report.render())
    return 0 if report.clean else 1


if __name__ == "__main__":
    sys.exit(main())
