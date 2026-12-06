"""
db.py — SQLAlchemy async engine, session factory, and all ORM models.

Models implement the full schema from architecture §5.1.

Usage
-----
    from src.core.db import AsyncSessionLocal, Base, engine

    # In an async context:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Question))
        questions = result.scalars().all()

    # To create all tables (called by scripts/setup_db.py):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from src.core.config import settings

# ── Engine & session factory ───────────────────────────────────────────────────

engine = create_async_engine(
    settings.database_url,
    echo=settings.app_env == "development",
    connect_args={"check_same_thread": False} if "sqlite" in settings.database_url else {},
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# ── Base ───────────────────────────────────────────────────────────────────────


class Base(DeclarativeBase):
    # Named constraints let Alembic batch migrations alter SQLite tables later.
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


# ── Helper ─────────────────────────────────────────────────────────────────────


def _uuid() -> str:
    return str(uuid.uuid4())


class UTCDateTime(TypeDecorator):
    """Stores UTC; always returns timezone-aware UTC (SQLite drops tzinfo otherwise)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime; pass a timezone-aware value (use the Clock)")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


# ── Models ─────────────────────────────────────────────────────────────────────


class SourceRegistry(Base):
    """Mirrors config/source_registry.yaml in the DB for query convenience."""

    __tablename__ = "source_registry"

    scheme_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scheme_name: Mapped[str] = mapped_column(String(256))
    source_url: Mapped[str] = mapped_column(String(1024))
    document_type: Mapped[str] = mapped_column(String(64))
    domain: Mapped[str] = mapped_column(String(256))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CorpusChunk(Base):
    """
    One chunk from an ingested source page.
    Embedding is stored in ChromaDB; this table holds metadata only.
    """

    __tablename__ = "corpus_chunk"

    # Deterministic: sha256(scheme_id|section_key|chunk_index)[:16] (arch §5.3), set by the chunker.
    chunk_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scheme_id: Mapped[str] = mapped_column(String(64), ForeignKey("source_registry.scheme_id"))
    section_key: Mapped[str] = mapped_column(String(64), index=True)
    source_url: Mapped[str] = mapped_column(String(1024))
    document_type: Mapped[str] = mapped_column(String(64))
    fetched_on: Mapped[date] = mapped_column(Date)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    text_preview: Mapped[str] = mapped_column(String(512))  # first 512 chars for display
    as_of: Mapped[date | None] = mapped_column(Date, nullable=True)  # source's as-of; not hashed
    source_fields: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)  # JSON paths


class PulseWindow(Base):
    """Tracks the time window covered by each weekly pulse run."""

    __tablename__ = "pulse_window"

    pulse_window_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    window_start: Mapped[datetime] = mapped_column(UTCDateTime)  # UTC, aware
    window_end: Mapped[datetime] = mapped_column(
        UTCDateTime
    )  # the cut-off of the run that published it
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    reviews: Mapped[list[Review]] = relationship("Review", back_populates="pulse_window_obj")
    pulse: Mapped[Pulse | None] = relationship(
        "Pulse", back_populates="pulse_window_obj", uselist=False
    )
    themes: Mapped[list[Theme]] = relationship("Theme", back_populates="pulse_window_obj")


class Review(Base):
    """PII-free Play Store review. Raw text is never stored."""

    __tablename__ = "review"

    synthetic_review_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    hashed_store_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    rating: Mapped[int] = mapped_column(Integer)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    text_redacted: Mapped[str] = mapped_column(Text)
    review_date: Mapped[date] = mapped_column(Date)
    # UTC, set by the Clock; the window claim compares it with run.started_at (arch §6.2).
    ingested_on: Mapped[datetime] = mapped_column(UTCDateTime, server_default=func.now())
    pulse_window_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("pulse_window.pulse_window_id"), nullable=True
    )

    pulse_window_obj: Mapped[PulseWindow | None] = relationship(
        "PulseWindow", back_populates="reviews"
    )
    theme_links: Mapped[list[ThemeReview]] = relationship(
        "ThemeReview", back_populates="review_obj"
    )


class Theme(Base):
    """A cluster theme produced by the clusterer for one pulse window."""

    __tablename__ = "theme"

    theme_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    label: Mapped[str] = mapped_column(String(256))
    pulse_window_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("pulse_window.pulse_window_id")
    )
    review_count: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[datetime] = mapped_column(UTCDateTime)  # UTC, aware
    window_end: Mapped[datetime] = mapped_column(
        UTCDateTime
    )  # the cut-off of the run that published it
    is_top_theme: Mapped[bool] = mapped_column(Boolean, default=False)
    is_fee_theme: Mapped[bool] = mapped_column(Boolean, default=False)

    pulse_window_obj: Mapped[PulseWindow] = relationship("PulseWindow", back_populates="themes")
    review_links: Mapped[list[ThemeReview]] = relationship(
        "ThemeReview", back_populates="theme_obj"
    )


class ReviewLabel(Base):
    """
    The clusterer's label for one review under one taxonomy version (plan task 2.5).

    A label belongs to the review, not to a window, so a Wednesday preview, a Thursday preview and
    Monday's run all reuse it and the model is asked about each review once. The key includes the
    taxonomy version: bumping the taxonomy makes the clusterer label reviews again.
    """

    __tablename__ = "review_label"

    synthetic_review_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("review.synthetic_review_id"), primary_key=True
    )
    taxonomy_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    theme_id: Mapped[str] = mapped_column(String(64), index=True)
    subtopic: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16))  # prefilter | model
    labelled_at: Mapped[datetime] = mapped_column(UTCDateTime)


class ThemeReview(Base):
    """Many-to-many join between Theme and Review."""

    __tablename__ = "theme_review"
    __table_args__ = (UniqueConstraint("theme_id", "synthetic_review_id"),)

    theme_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("theme.theme_id"), primary_key=True
    )
    synthetic_review_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("review.synthetic_review_id"), primary_key=True
    )
    #: The fee/other subtopic the review was labelled with (taxonomy §4.4), for per-subtopic counts.
    subtopic: Mapped[str | None] = mapped_column(String(64), nullable=True)

    theme_obj: Mapped[Theme] = relationship("Theme", back_populates="review_links")
    review_obj: Mapped[Review] = relationship("Review", back_populates="theme_links")


class Pulse(Base):
    """The weekly product pulse document."""

    __tablename__ = "pulse"

    pulse_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    # NULL for a preview (task 2.14): a manual run claims no window. A real pulse has exactly one.
    pulse_window_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("pulse_window.pulse_window_id"), unique=True, nullable=True
    )
    #: preview (manual run, nothing claimed or published) | validated (stored, Google steps pending)
    #: | published | partially_published. A blocked run stores no pulse.
    status: Mapped[str] = mapped_column(String(24), default="validated", server_default="validated")
    #: The taxonomy version the themes were counted under; trends compare only equal versions (2.15).
    taxonomy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The week-on-week comparison as JSON (``TrendReport.to_json``): baseline, compared or not comparable.
    trend_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text)
    word_count: Mapped[int] = mapped_column(Integer)
    doc_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    gmail_draft_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    #: How the last Docs / Gmail attempt ended (published, skipped, failed, uncertain, not_configured /
    #: created, skipped, failed, not_configured). The Docs MCP server cannot read a Doc, so ``uncertain``
    #: (the append may have landed) is what stops a republish from appending the pulse twice (task 2.18).
    docs_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    gmail_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    pulse_window_obj: Mapped[PulseWindow | None] = relationship(
        "PulseWindow", back_populates="pulse"
    )


class FeeExplainer(Base):
    """A canonical fee explainer, potentially reused by the response loop."""

    __tablename__ = "fee_explainer"

    explainer_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    #: The pulse this explainer was written for (a preview's explainer is never canonical).
    pulse_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("pulse.pulse_id"), nullable=True
    )
    fee_topic: Mapped[str] = mapped_column(String(256), index=True)
    content: Mapped[str] = mapped_column(Text)
    bullet_count: Mapped[int] = mapped_column(Integer)
    source_link_1: Mapped[str] = mapped_column(String(1024))
    source_link_2: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    last_checked: Mapped[date] = mapped_column(Date)
    is_canonical: Mapped[bool] = mapped_column(Boolean, default=False)
    reuse_count: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    drafts: Mapped[list[Draft]] = relationship("Draft", back_populates="canonical_explainer")


class Question(Base):
    """An incoming support question (always PII-redacted)."""

    __tablename__ = "question"

    question_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    text_redacted: Mapped[str] = mapped_column(Text)
    #: How many PII spans the entry filter replaced (count only; never what they were). Task 3.1.
    pii_redaction_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    received_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    status: Mapped[str] = mapped_column(String(32), default="pending")
    # status values: pending | in_progress | approved | rejected | flagged

    drafts: Mapped[list[Draft]] = relationship("Draft", back_populates="question_obj")


class Draft(Base):
    """A reply draft generated by the response loop."""

    __tablename__ = "draft"

    draft_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    question_id: Mapped[str] = mapped_column(String(64), ForeignKey("question.question_id"))
    reply_text: Mapped[str] = mapped_column(Text)
    citation_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    last_checked: Mapped[date | None] = mapped_column(Date, nullable=True)
    routing_team: Mapped[str | None] = mapped_column(String(128), nullable=True)
    routing_priority: Mapped[str | None] = mapped_column(String(32), nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_explainer_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("fee_explainer.explainer_id"), nullable=True
    )
    reviewer_status: Mapped[str] = mapped_column(String(32), default="pending")
    # reviewer_status: pending | pass | hard_fail | flagged
    reviewer_flags: Mapped[str | None] = mapped_column(Text, nullable=True)
    rework_count: Mapped[int] = mapped_column(Integer, default=0)
    refinement_round: Mapped[int] = mapped_column(Integer, default=0)
    approval_status: Mapped[str] = mapped_column(String(32), default="pending")
    # approval_status: pending | approved | edited | rejected
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    question_obj: Mapped[Question] = relationship("Question", back_populates="drafts")
    canonical_explainer: Mapped[FeeExplainer | None] = relationship(
        "FeeExplainer", back_populates="drafts"
    )
    agent_logs: Mapped[list[AgentLog]] = relationship("AgentLog", back_populates="draft_obj")


class AgentLog(Base):
    """Per-agent-call trace record. Input is hashed — never stored raw."""

    __tablename__ = "agent_log"

    log_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    question_id: Mapped[str] = mapped_column(String(64), ForeignKey("question.question_id"))
    draft_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("draft.draft_id"), nullable=True
    )
    agent_name: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(32))  # SHA-256 hex[:16]
    output_summary: Mapped[str] = mapped_column(Text)
    fired_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)

    draft_obj: Mapped[Draft | None] = relationship("Draft", back_populates="agent_logs")


class SupportSignal(Base):
    """A support-sourced signal surfaced in the product pulse (cross-loop link)."""

    __tablename__ = "support_signal"

    signal_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    question_cluster_label: Mapped[str] = mapped_column(String(256))
    occurrence_count: Mapped[int] = mapped_column(Integer)
    window_start: Mapped[datetime] = mapped_column(UTCDateTime)  # UTC, aware
    window_end: Mapped[datetime] = mapped_column(
        UTCDateTime
    )  # the cut-off of the run that published it
    target_pulse_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("pulse.pulse_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class PipelineRun(Base):
    """One ingestion or weekly-loop run. A 'running' row is that pipeline's lock (arch §11.3)."""

    __tablename__ = "pipeline_run"
    __table_args__ = (
        # At most one running row per pipeline: the database enforces the lock.
        Index(
            "uq_pipeline_run_one_running",
            "pipeline",
            unique=True,
            sqlite_where=text("status = 'running'"),
            postgresql_where=text("status = 'running'"),
        ),
    )

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    pipeline: Mapped[str] = mapped_column(String(32))  # ingestion | weekly_loop
    trigger: Mapped[str] = mapped_column(String(32))  # scheduled | manual | catch_up
    status: Mapped[str] = mapped_column(String(32), default="running")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON, PII-free
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)

    alerts: Mapped[list[Alert]] = relationship("Alert", back_populates="run")


class Alert(Base):
    __tablename__ = "alert"

    alert_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    run_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("pipeline_run.run_id"), nullable=True
    )
    severity: Mapped[str] = mapped_column(String(16))  # info | warning | error
    code: Mapped[str] = mapped_column(String(64), index=True)
    message: Mapped[str] = mapped_column(Text)
    raised_at: Mapped[datetime] = mapped_column(UTCDateTime)
    acknowledged_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    run: Mapped[PipelineRun | None] = relationship("PipelineRun", back_populates="alerts")
