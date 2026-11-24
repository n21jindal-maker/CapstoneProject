"""
test_db.py — Unit tests for the ORM models and database layer.
"""

from __future__ import annotations

import hashlib
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.core.db import (
    AgentLog,
    CorpusChunk,
    Draft,
    FeeExplainer,
    Question,
    Review,
    SourceRegistry,
)


@pytest.mark.asyncio
class TestDatabaseModels:
    async def test_create_source_registry_entry(self, db_session) -> None:
        entry = SourceRegistry(
            scheme_id="hdfc-large-cap",
            scheme_name="HDFC Large Cap Fund",
            source_url="https://groww.in/mutual-funds/hdfc-large-cap-fund-direct-growth",
            document_type="scheme_page",
            domain="groww.in",
            active=True,
        )
        db_session.add(entry)
        await db_session.commit()

        result = await db_session.execute(
            select(SourceRegistry).where(SourceRegistry.scheme_id == "hdfc-large-cap")
        )
        fetched = result.scalar_one()
        assert fetched.scheme_name == "HDFC Large Cap Fund"
        assert fetched.active is True

    async def test_create_question_and_draft(self, db_session) -> None:
        question = Question(
            question_id="q-001",
            text_redacted="What is the exit load for HDFC Mid Cap?",
            status="pending",
        )
        db_session.add(question)
        await db_session.commit()

        draft = Draft(
            draft_id="d-001",
            question_id="q-001",
            reply_text="The exit load for HDFC Mid Cap Fund is 1% if redeemed within 1 year.",
            citation_url="https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
            last_checked=date.today(),
            routing_team="support",
            routing_priority="medium",
            reviewer_status="pass",
            approval_status="pending",
        )
        db_session.add(draft)
        await db_session.commit()

        result = await db_session.execute(select(Draft).where(Draft.question_id == "q-001"))
        fetched = result.scalar_one()
        assert fetched.draft_id == "d-001"
        assert fetched.reviewer_status == "pass"

    async def test_review_uniqueness_on_hashed_id(self, db_session) -> None:

        review1 = Review(
            synthetic_review_id="rev-001",
            hashed_store_id="same-hash",
            rating=3,
            text_redacted="Some review text.",
            review_date=date.today(),
        )
        review2 = Review(
            synthetic_review_id="rev-002",
            hashed_store_id="same-hash",  # duplicate hash
            rating=4,
            text_redacted="Another review.",
            review_date=date.today(),
        )
        db_session.add(review1)
        await db_session.commit()
        db_session.add(review2)
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()

    async def test_corpus_chunk_creation(self, db_session) -> None:
        # Need source registry entry first (FK)
        entry = SourceRegistry(
            scheme_id="hdfc-mid-cap",
            scheme_name="HDFC Mid Cap Fund",
            source_url="https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
            document_type="scheme_page",
            domain="groww.in",
        )
        db_session.add(entry)
        await db_session.commit()

        chunk = CorpusChunk(
            chunk_id="chunk-001",
            scheme_id="hdfc-mid-cap",
            source_url="https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
            document_type="scheme_page",
            fetched_on=date.today(),
            content_hash="abc123def456",
            text_preview="Exit Load: 1% if redeemed within 1 year.",
            section_key="exit_load",
            as_of=date(2026, 11, 19),
            source_fields=["scheme_name", "exit_load"],
        )
        db_session.add(chunk)
        await db_session.commit()

        result = await db_session.execute(
            select(CorpusChunk).where(CorpusChunk.chunk_id == "chunk-001")
        )
        fetched = result.scalar_one()
        assert fetched.content_hash == "abc123def456"
        assert fetched.scheme_id == "hdfc-mid-cap"
        assert fetched.section_key == "exit_load"
        assert fetched.as_of == date(2026, 11, 19)
        assert fetched.source_fields == ["scheme_name", "exit_load"]

    async def test_agent_log_stores_hash_not_content(self, db_session) -> None:
        question = Question(
            question_id="q-002",
            text_redacted="What is ELSS lock-in?",
            status="pending",
        )
        db_session.add(question)
        await db_session.commit()

        raw_input = "What is ELSS lock-in?"
        input_hash = hashlib.sha256(raw_input.encode()).hexdigest()[:16]

        log_entry = AgentLog(
            question_id="q-002",
            agent_name="facts_agent",
            input_hash=input_hash,
            output_summary="ELSS lock-in is 3 years per scheme document.",
            latency_ms=320,
        )
        db_session.add(log_entry)
        await db_session.commit()

        result = await db_session.execute(
            select(AgentLog).where(AgentLog.agent_name == "facts_agent")
        )
        fetched = result.scalar_one()
        assert fetched.input_hash == input_hash
        # Verify raw input is NOT stored
        assert raw_input not in fetched.input_hash
        assert fetched.latency_ms == 320

    async def test_fee_explainer_canonical_flag(self, db_session) -> None:
        explainer = FeeExplainer(
            explainer_id="exp-001",
            fee_topic="exit_load",
            content="• Exit load is 1% if redeemed within 1 year.\n• No exit load after 1 year.",
            bullet_count=2,
            source_link_1="https://groww.in/mutual-funds/hdfc-mid-cap-fund-direct-growth",
            last_checked=date.today(),
            is_canonical=True,
            reuse_count=0,
        )
        db_session.add(explainer)
        await db_session.commit()

        result = await db_session.execute(
            select(FeeExplainer).where(FeeExplainer.fee_topic == "exit_load")
        )
        fetched = result.scalar_one()
        assert fetched.is_canonical is True
        assert fetched.reuse_count == 0


def test_corpus_chunk_id_has_no_random_default() -> None:
    # chunk_id is deterministic (arch §5.3) and always set by the chunker.
    assert CorpusChunk.__table__.c.chunk_id.default is None
    assert CorpusChunk.__table__.c.section_key.nullable is False
