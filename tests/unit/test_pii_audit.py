"""PII audit finds raw PII in every store, ignores IDs, and never echoes values."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.core.db import Base, Question, SourceRegistry
from src.core.pii_audit import run_audit
from src.core.vector_store import Chunk, VectorStore

RAW_PAN = "ABCDE1234F"
RAW_PHONE = "9876543210"


@pytest.fixture
def db_url(tmp_path) -> str:
    path = tmp_path / "audit.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(
            SourceRegistry(
                scheme_id="hdfc-mid-cap",
                scheme_name="HDFC Mid Cap",
                source_url="https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
                document_type="scheme_page",
                domain="groww.in",
            )
        )
        s.add(Question(question_id="q-clean", text_redacted="My PAN is [PAN-REDACTED]"))
        s.commit()
    engine.dispose()
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def _insert_raw_pii_question(db_url: str) -> None:
    engine = create_engine(db_url.replace("+aiosqlite", ""))
    with Session(engine) as s:
        s.add(Question(question_id="q-leak", text_redacted=f"My PAN is {RAW_PAN}"))
        s.commit()
    engine.dispose()


def test_clean_stores_pass(db_url, tmp_path):
    report = run_audit(db_url, None, tmp_path / "no-logs")
    assert report.clean
    assert report.scanned["db_values"] > 0


def test_raw_pii_in_database_is_found(db_url, tmp_path):
    _insert_raw_pii_question(db_url)
    report = run_audit(db_url, None, None)
    assert report.findings[("db:question.text_redacted", "pan")] == 1


def test_raw_pii_in_logs_and_vector_store_is_found(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(f"user said call me at {RAW_PHONE}\n", encoding="utf-8")
    store = VectorStore.in_memory("audit_test")
    store.upsert(
        [
            Chunk(
                chunk_id="c1",
                scheme_id="hdfc-mid-cap",
                source_url="https://groww.in/x",
                document_type="scheme_page",
                fetched_on=date(2026, 11, 21),
                content_hash="h",
                text="contact user@example.com",
            )
        ],
        [[1.0, 0.0]],
    )
    report = run_audit(None, store, log_dir)
    assert report.findings[("log:app.log", "phone")] == 1
    assert report.findings[("vector:documents", "email")] == 1


def test_report_never_contains_the_pii_value(db_url):
    _insert_raw_pii_question(db_url)
    rendered = run_audit(db_url, None, None).render()
    assert "FAILED" in rendered
    assert RAW_PAN not in rendered
