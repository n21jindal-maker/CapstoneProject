"""
pipeline.py — ingestion orchestrator (task 1.5; arch §6.1).

    fetcher → parser → chunker → embedder → vector store (+ SQL mirror)

    result = await run_ingestion(session, registry=registry, fetcher=fetcher,
                                 embedder=embedder, store=store)

Behaviour:

* Takes the ``ingestion`` run lock (``start_run``); a second concurrent run raises
  ``PipelineBusy`` (the API maps it to 409).
* Reads the active sources from the registry, one at a time.
* Failure-mode table (arch §6.1), keyed on whether the source already has chunks:

  | condition                         | first run (no chunks)       | later runs                    |
  |-----------------------------------|-----------------------------|-------------------------------|
  | fetch fails / page parses empty   | run ``failed`` (loud)       | keep previous chunks + ALERT  |
  | embedding model unavailable       | run ``failed``              | run ``failed``                |

* A source's chunks are embedded in full before anything is written (``sync_scheme``), so a
  source is updated atomically.
* ``PIPELINE_RUN.summary`` records the sources fetched, changed and failed, and chunk counts.

Final status: ``succeeded``; ``succeeded_with_failures`` (a later-run source kept its previous
chunks); ``failed``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.clock import Clock, system_clock
from src.core.db import SourceRegistry as SourceRegistryRow
from src.core.embedder import Embedder, EmbeddingUnavailable
from src.core.logging import get_logger
from src.core.registry import SchemeSource, SourceRegistry
from src.core.runs import FinalStatus, Trigger, finish_run, raise_alert, start_run
from src.core.vector_store import EmbeddingModelMismatch, VectorStore
from src.ingestion.chunker import ChunkedSource, chunk_source
from src.ingestion.embedding import sync_scheme
from src.ingestion.fetcher import FetchFailure, PageFetcher

log = get_logger(__name__)

TOPIC_MISSING_CODE = "topic_missing"
SECTION_LOST_CODE = "ingestion_section_lost"  # parsed OK, but a stored section vanished (edge 1.3)
SOURCE_ERROR_CODE = "ingestion_source_error"  # unexpected exception while ingesting one source


@dataclass
class SourceOutcome:
    scheme_id: str
    status: str  # synced | unchanged | failed | kept_previous
    code: str | None = None  # ingestion_fetch_failed | ingestion_parse_empty | ...
    detail: str | None = None
    added: int = 0
    changed: int = 0
    unchanged: int = 0
    removed: int = 0
    missing_topics: list[str] = field(default_factory=list)
    lost_sections: list[str] = field(default_factory=list)


@dataclass
class IngestionResult:
    run_id: str
    status: FinalStatus
    outcomes: list[SourceOutcome]
    summary: dict[str, Any]


async def _sync_registry_rows(session: AsyncSession, sources: list[SchemeSource]) -> None:
    """Mirror the registry into SQL; ``corpus_chunk`` rows reference it."""
    existing = {
        r.scheme_id: r for r in (await session.execute(select(SourceRegistryRow))).scalars()
    }
    for s in sources:
        row = existing.get(s.scheme_id)
        if row is None:
            row = SourceRegistryRow(scheme_id=s.scheme_id)
            session.add(row)
        row.scheme_name = s.scheme_name
        row.source_url = s.source_url
        row.document_type = s.document_type
        row.domain = s.domain
        row.active = s.active
    await session.commit()


def _summarise(outcomes: list[SourceOutcome], total_sources: int) -> dict[str, Any]:
    return {
        "sources_total": total_sources,
        "sources_fetched": sum(1 for o in outcomes if o.status in ("synced", "unchanged")),
        "sources_changed": sorted(o.scheme_id for o in outcomes if o.status == "synced"),
        "sources_unchanged": sorted(o.scheme_id for o in outcomes if o.status == "unchanged"),
        "sources_failed": [
            {"scheme_id": o.scheme_id, "code": o.code, "kept_previous": o.status == "kept_previous"}
            for o in outcomes
            if o.status in ("failed", "kept_previous")
        ],
        "chunks_added": sum(o.added for o in outcomes),
        "chunks_changed": sum(o.changed for o in outcomes),
        "chunks_unchanged": sum(o.unchanged for o in outcomes),
        "chunks_removed": sum(o.removed for o in outcomes),
        "sections_lost": {o.scheme_id: o.lost_sections for o in outcomes if o.lost_sections},
        "topics_missing": {o.scheme_id: o.missing_topics for o in outcomes if o.missing_topics},
    }


async def run_ingestion(
    session: AsyncSession,
    *,
    registry: SourceRegistry,
    fetcher: PageFetcher,
    embedder: Embedder,
    store: VectorStore,
    trigger: Trigger = "manual",
    actor: str | None = None,
    clock: Clock = system_clock,
) -> IngestionResult:
    run = await start_run(session, "ingestion", trigger=trigger, actor=actor, clock=clock)
    sources = registry.active_sources()
    outcomes: list[SourceOutcome] = []
    status: FinalStatus = "succeeded"
    fatal: str | None = None

    try:
        await _sync_registry_rows(session, sources)
        ident = embedder.identity
        try:
            store.bind_model(ident.model, ident.revision, ident.dimension)
        except EmbeddingModelMismatch as exc:
            fatal = exc.code
            await raise_alert(session, exc.code, str(exc), "error", run, clock)
            raise

        for source in sources:
            first_run = not store.get_hashes(source.scheme_id)
            outcome = await _ingest_source(
                session, source, first_run, fetcher, embedder, store, run, clock
            )
            outcomes.append(outcome)
            if outcome.code == "embedding_unavailable":
                fatal = outcome.code  # the model is down; every later source would fail too
                break

        if fatal or any(o.status == "failed" for o in outcomes):
            status = "failed"
        elif any(o.status == "kept_previous" or o.lost_sections for o in outcomes):
            status = "succeeded_with_failures"
    except BaseException:
        status = "failed"
        await finish_run(session, run, "failed", _summarise(outcomes, len(sources)), clock)
        raise

    summary = _summarise(outcomes, len(sources))
    await finish_run(session, run, status, summary, clock)
    log.info("ingestion_finished", category="ingestion", status=status, **summary)
    return IngestionResult(run.run_id, status, outcomes, summary)


async def _ingest_source(
    session: AsyncSession,
    source: SchemeSource,
    first_run: bool,
    fetcher: PageFetcher,
    embedder: Embedder,
    store: VectorStore,
    run: Any,
    clock: Clock,
) -> SourceOutcome:
    sid = source.scheme_id

    async def failed(code: str, detail: str) -> SourceOutcome:
        if first_run:
            await raise_alert(session, code, f"{sid}: {detail}", "error", run, clock)
            return SourceOutcome(sid, "failed", code, detail)
        # Later run: the previous chunks stay live with their old fetched_on.
        await raise_alert(
            session, code, f"{sid}: {detail} (previous chunks kept)", "warning", run, clock
        )
        return SourceOutcome(sid, "kept_previous", code, detail)

    try:
        fetched = await fetcher.fetch(source)
        if isinstance(fetched, FetchFailure):
            return await failed(fetched.code, f"{fetched.reason.value}: {fetched.detail}")

        chunked = chunk_source(source, fetched)
        if not isinstance(chunked, ChunkedSource):
            return await failed(chunked.code, chunked.detail)

        diff = await sync_scheme(sid, chunked.chunks, embedder, store, session)
    except EmbeddingUnavailable as exc:
        await raise_alert(session, "embedding_unavailable", str(exc), "error", run, clock)
        return SourceOutcome(sid, "failed", "embedding_unavailable", str(exc))
    except Exception as exc:  # noqa: BLE001 - one broken source must not stop the others
        log.exception(SOURCE_ERROR_CODE, category="ingestion", scheme_id=sid)
        await session.rollback()
        return await failed(SOURCE_ERROR_CODE, f"{type(exc).__name__}: {exc}")

    for section in diff.lost_sections:
        await raise_alert(
            session,
            SECTION_LOST_CODE,
            f"{sid}: section {section!r} is no longer on the page; previous chunk kept",
            "warning",
            run,
            clock,
        )

    for topic in chunked.missing_topics:
        await raise_alert(
            session,
            TOPIC_MISSING_CODE,
            f"{sid}: no chunk for topic {topic!r}",
            "warning",
            run,
            clock,
        )
    return SourceOutcome(
        sid,
        "unchanged" if diff.is_unchanged else "synced",
        added=len(diff.added),
        changed=len(diff.changed),
        unchanged=len(diff.unchanged),
        removed=len(diff.removed_ids),
        missing_topics=list(chunked.missing_topics),
        lost_sections=list(diff.lost_sections),
    )
