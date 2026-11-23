"""
pii_audit.py — Scan every store for raw PII (Definition of Done item 5, eval 6.10).

Runs every PII regex over:
  * every text column of every table in the metadata store (IDs and hashes skipped),
  * every document and string metadata value in the vector store,
  * every file in the log directory.

Findings report *where* PII was found and *which type* — never the value itself,
so the report is safe to print in CI.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import String, Text, create_engine, select
from sqlalchemy.engine import make_url

from src.core.db import Base
from src.core.pii import pii_redactor
from src.core.vector_store import VectorStore

_SKIP_SUFFIXES = ("_id", "_hash")
_LOG_PATTERNS = ("*.log", "*.log.*", "*.jsonl", "*.txt")


@dataclass
class AuditReport:
    findings: Counter[tuple[str, str]] = field(default_factory=Counter)  # (location, pii_type)
    scanned: Counter[str] = field(default_factory=Counter)  # source kind -> values scanned

    @property
    def clean(self) -> bool:
        return not self.findings

    def record(self, location: str, text: str | None) -> None:
        if not text:
            return
        for pii_type in pii_redactor.scan_flags(text):
            self.findings[(location, pii_type)] += 1

    def render(self) -> str:
        lines = [f"scanned: {dict(self.scanned)}"]
        if self.clean:
            lines.append("PII audit: CLEAN (0 raw PII values)")
        else:
            lines.append(f"PII audit: FAILED ({sum(self.findings.values())} raw PII values)")
            for (location, pii_type), n in sorted(self.findings.items()):
                lines.append(f"  {location}: {pii_type} x{n}")
        return "\n".join(lines)


def _sync_url(database_url: str) -> str:
    url = make_url(database_url)
    return str(url.set(drivername=url.drivername.split("+")[0]))


def _scannable_columns(table) -> list:
    return [
        col
        for col in table.columns
        if isinstance(col.type, String | Text)
        and not col.primary_key
        and not col.foreign_keys
        and not col.name.endswith(_SKIP_SUFFIXES)
    ]


def audit_database(report: AuditReport, database_url: str) -> None:
    engine = create_engine(_sync_url(database_url))
    try:
        with engine.connect() as conn:
            for table in Base.metadata.sorted_tables:
                columns = _scannable_columns(table)
                if not columns or not engine.dialect.has_table(conn, table.name):
                    continue
                for row in conn.execute(select(*columns)):
                    for col, value in zip(columns, row, strict=True):
                        report.scanned["db_values"] += 1
                        report.record(f"db:{table.name}.{col.name}", value)
    finally:
        engine.dispose()


def audit_vector_store(report: AuditReport, store: VectorStore, batch: int = 500) -> None:
    total = store.count()
    for offset in range(0, total, batch):
        res = store.collection.get(include=["documents", "metadatas"], limit=batch, offset=offset)
        for doc in res["documents"] or []:
            report.scanned["vector_documents"] += 1
            report.record("vector:documents", doc)
        for meta in res["metadatas"] or []:
            for key, value in (meta or {}).items():
                if isinstance(value, str) and not key.endswith(_SKIP_SUFFIXES):
                    report.record(f"vector:metadata.{key}", value)


def _log_files(log_dir: Path) -> Iterable[Path]:
    seen: set[Path] = set()
    for pattern in _LOG_PATTERNS:
        for path in log_dir.rglob(pattern):
            if path.is_file() and path not in seen:
                seen.add(path)
                yield path


def audit_logs(report: AuditReport, log_dir: Path) -> None:
    if not log_dir.exists():
        return
    for path in _log_files(log_dir):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                report.scanned["log_lines"] += 1
                report.record(f"log:{path.name}", line)


def run_audit(
    database_url: str | None,
    store: VectorStore | None,
    log_dir: Path | None,
) -> AuditReport:
    report = AuditReport()
    if database_url:
        audit_database(report, database_url)
    if store is not None:
        audit_vector_store(report, store)
    if log_dir is not None:
        audit_logs(report, log_dir)
    return report
