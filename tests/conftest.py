"""
conftest.py — Shared pytest fixtures for the entire test suite.

Provides:
  - mock LLM client (no network calls)
  - in-memory async SQLite database
  - sample redacted reviews
  - mock corpus chunks
  - mock registry (5 HDFC schemes)
"""

from __future__ import annotations

import os

# Use SQLAlchemy's pure-Python code paths. Windows Smart App Control blocks the
# unsigned compiled extension (sqlalchemy/engine/_row_cy*.pyd) with
# "DLL load failed ... An Application Control policy has blocked this file".
# Must be set before anything imports sqlalchemy; behaviour is identical.
os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")

import asyncio  # noqa: E402
from collections.abc import AsyncGenerator
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.core.db import Base
from src.core.pii import PIIRedactor

# ── Event loop ────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


# ── In-memory database ────────────────────────────────────────────────────────


@pytest_asyncio.fixture(scope="function")
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Provide a fresh in-memory SQLite session per test function."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


# ── Mock LLM client ───────────────────────────────────────────────────────────


@pytest.fixture
def mock_llm(monkeypatch):
    """Patch llm_client to use the mock provider."""
    from src.core.llm import llm_client

    llm_client.use_mock()
    return llm_client


# ── PII Redactor ───────────────────────────────────────────────────────────────


@pytest.fixture
def redactor() -> PIIRedactor:
    return PIIRedactor()


# ── Sample data ───────────────────────────────────────────────────────────────


@pytest.fixture
def sample_reviews() -> list[dict]:
    """Already-redacted reviews (synthetic IDs assigned)."""
    return [
        {
            "synthetic_review_id": "rev-001",
            "hashed_store_id": "hash-aaa",
            "rating": 2,
            "title": "Exit load confusion",
            "text_redacted": "I was charged exit load after 1 year. No one explained this.",
            "review_date": date.today() - timedelta(days=5),
        },
        {
            "synthetic_review_id": "rev-002",
            "hashed_store_id": "hash-bbb",
            "rating": 1,
            "title": "SIP debit issue",
            "text_redacted": "SIP was debited twice this month. Very frustrating.",
            "review_date": date.today() - timedelta(days=3),
        },
        {
            "synthetic_review_id": "rev-003",
            "hashed_store_id": "hash-ccc",
            "rating": 3,
            "title": "Statement download problem",
            "text_redacted": "Cannot download capital gains statement. App crashes.",
            "review_date": date.today() - timedelta(days=1),
        },
        {
            "synthetic_review_id": "rev-004",
            "hashed_store_id": "hash-ddd",
            "rating": 2,
            "title": "Expense ratio question",
            "text_redacted": "Why does the expense ratio change every month?",
            "review_date": date.today() - timedelta(days=2),
        },
        {
            "synthetic_review_id": "rev-005",
            "hashed_store_id": "hash-eee",
            "rating": 4,
            "title": "ELSS lock-in",
            "text_redacted": "Good app but ELSS lock-in period is not clearly explained.",
            "review_date": date.today() - timedelta(days=4),
        },
    ]


@pytest.fixture
def sample_corpus_chunks() -> list[dict]:
    """Mock corpus chunks (metadata only; embeddings handled by mock vector store)."""
    return [
        {
            "chunk_id": "chunk-001",
            "scheme_id": "hdfc-large-cap",
            "source_url": "https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth",
            "document_type": "scheme_page",
            "fetched_on": date.today(),
            "content_hash": "abc123",
            "text_preview": "Expense Ratio: 0.78% per annum for Direct Plan.",
        },
        {
            "chunk_id": "chunk-002",
            "scheme_id": "hdfc-elss",
            "source_url": "https://groww.in/mutual-funds/hdfc-elss-tax-saver-fund-direct-plan-growth",
            "document_type": "scheme_page",
            "fetched_on": date.today(),
            "content_hash": "def456",
            "text_preview": "Lock-in Period: 3 years from the date of investment (mandatory for ELSS).",
        },
        {
            "chunk_id": "chunk-003",
            "scheme_id": "hdfc-mid-cap",
            "source_url": "https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
            "document_type": "scheme_page",
            "fetched_on": date.today(),
            "content_hash": "ghi789",
            "text_preview": "Exit Load: 1% if redeemed within 1 year from date of allotment.",
        },
    ]


@pytest.fixture
def sample_question() -> dict:
    """A sample redacted question ready for the response loop."""
    return {
        "question_id": "q-test-001",
        "text_redacted": "What is the exit load for HDFC Mid Cap Fund?",
        "received_at": datetime.utcnow(),
        "status": "pending",
    }
