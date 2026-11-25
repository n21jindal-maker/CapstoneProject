"""Ingestion orchestrator (task 1.5): fetcher → parser → chunker → embedder → store."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from src.core.clock import FrozenClock
from src.core.db import Alert, CorpusChunk, PipelineRun
from src.core.embedder import EmbeddingUnavailable, FakeEmbedder
from src.core.registry import SchemeSource, SourceRegistry
from src.core.runs import PipelineBusy, start_run
from src.core.vector_store import EmbeddingModelMismatch, VectorStore
from src.ingestion.fetcher import FetchedPage, FetchFailure, FetchFailureReason
from src.ingestion.pipeline import run_ingestion

FIXTURES = Path("tests/fixtures/groww")
REGISTRY = SourceRegistry(path=Path("config/source_registry.yaml"))
FIXTURE_FOR = {
    "hdfc-large-cap": "hdfc-large-cap",
    "hdfc-mid-cap": "hdfc-mid-cap",
    "hdfc-small-cap": "hdfc-small-cap",
    "hdfc-elss": "hdfc-elss",
    "hdfc-gold-etf-fof": "hdfc-gold-etf-fof",
    "groww-help-elss-tax-statement": "help-elss-tax-statement",
    "groww-help-cas": "help-cas",
}
T1 = datetime(2026, 11, 24, 3, 0, tzinfo=UTC)  # Monday 08:30 IST


def _data(scheme_id: str) -> dict:
    return json.loads((FIXTURES / f"{FIXTURE_FOR[scheme_id]}.json").read_text(encoding="utf-8"))


def _html(data: dict | None) -> str:
    script = (
        ""
        if data is None
        else f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
    )
    return f"<html><body><h1>Page</h1>{script}</body></html>"


class FakeFetcher:
    """Serves the spike pages; per-source overrides can be a dict, None (empty page) or a reason."""

    def __init__(self, clock: FrozenClock) -> None:
        self.clock = clock
        self.overrides: dict[str, object] = {}
        self.fetched: list[str] = []

    async def fetch(self, source: SchemeSource):
        self.fetched.append(source.scheme_id)
        override = self.overrides.get(source.scheme_id, "default")
        if isinstance(override, FetchFailureReason):
            return FetchFailure(
                source.scheme_id, source.source_url, override, "boom", self.clock.now(), 503
            )
        data = _data(source.scheme_id) if override == "default" else override
        return FetchedPage(
            scheme_id=source.scheme_id,
            source_url=source.source_url,
            final_url=source.source_url,
            status_code=200,
            content_type="text/html",
            html=_html(data),
            fetched_at=self.clock.now(),
        )


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T1)


@pytest.fixture
def fetcher(clock) -> FakeFetcher:
    return FakeFetcher(clock)


@pytest.fixture
def store() -> VectorStore:
    return VectorStore.in_memory("t_pipeline_run")


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder()


async def _run(db_session, fetcher, embedder, store, clock, **kw):
    return await run_ingestion(
        db_session,
        registry=REGISTRY,
        fetcher=fetcher,
        embedder=embedder,
        store=store,
        clock=clock,
        **kw,
    )


async def _alerts(db_session) -> list[Alert]:
    return list((await db_session.execute(select(Alert))).scalars())


class TestFirstRun:
    async def test_ingests_every_active_source(self, db_session, fetcher, embedder, store, clock):
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "succeeded"
        assert store.count() == 47  # arch: 47 chunks for the current registry
        assert fetcher.fetched == [s.scheme_id for s in REGISTRY.active_sources()]
        assert len(embedder.passage_calls) == 7  # one batch per source
        sql_rows = (await db_session.execute(select(CorpusChunk))).scalars().all()
        assert len(sql_rows) == 47

    async def test_run_summary_logs_fetched_changed_failed(
        self, db_session, fetcher, embedder, store, clock
    ):
        result = await _run(db_session, fetcher, embedder, store, clock)
        run = (await db_session.execute(select(PipelineRun))).scalar_one()
        summary = json.loads(run.summary)
        assert run.pipeline == "ingestion" and run.status == "succeeded"
        assert summary["sources_total"] == summary["sources_fetched"] == 7
        assert len(summary["sources_changed"]) == 7 and summary["sources_failed"] == []
        assert summary["chunks_added"] == 47
        assert summary["topics_missing"]["hdfc-elss"] == ["section_80c"]
        assert result.summary == summary

    async def test_missing_topics_raise_warning_alerts(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        codes = {(a.code, a.severity) for a in await _alerts(db_session)}
        assert ("topic_missing", "warning") in codes

    async def test_fetch_failure_on_first_run_fails_loudly(
        self, db_session, fetcher, embedder, store, clock
    ):
        fetcher.overrides["hdfc-mid-cap"] = FetchFailureReason.HTTP_ERROR
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "failed"
        alerts = [a for a in await _alerts(db_session) if a.code == "ingestion_fetch_failed"]
        assert len(alerts) == 1 and alerts[0].severity == "error"
        assert "hdfc-mid-cap" in alerts[0].message

    async def test_parse_empty_on_first_run_fails_loudly(
        self, db_session, fetcher, embedder, store, clock
    ):
        fetcher.overrides["hdfc-elss"] = None  # page without __NEXT_DATA__
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "failed"
        assert any(a.code == "ingestion_parse_empty" for a in await _alerts(db_session))
        assert store.get_hashes("hdfc-elss") == {}


class TestLaterRuns:
    async def test_unchanged_rerun_only_refreshes_fetched_on(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        embedder.passage_calls.clear()
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock, trigger="scheduled")

        assert result.status == "succeeded"
        assert embedder.passage_calls == []  # no embedding calls
        assert result.summary["sources_changed"] == []
        assert len(result.summary["sources_unchanged"]) == 7
        metas = store.collection.get(include=["metadatas"])["metadatas"]
        assert {m["fetched_on"] for m in metas} == {"2026-12-01"}

    async def test_only_the_changed_chunk_is_reembedded(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        embedder.passage_calls.clear()
        fetcher.overrides["hdfc-large-cap"] = _patch_exit_load(
            copy.deepcopy(_data("hdfc-large-cap"))
        )
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)

        assert result.summary["sources_changed"] == ["hdfc-large-cap"]
        assert result.summary["chunks_changed"] >= 1
        assert (
            sum(len(b) for b in embedder.passage_calls)
            == result.summary["chunks_changed"] + result.summary["chunks_added"]
        )

    async def test_fetch_failure_keeps_previous_chunks_and_old_fetched_on(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        before = store.collection.get(ids=list(store.get_hashes("hdfc-mid-cap")))
        fetcher.overrides["hdfc-mid-cap"] = FetchFailureReason.TIMEOUT
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)

        assert result.status == "succeeded_with_failures"
        assert result.summary["sources_failed"] == [
            {"scheme_id": "hdfc-mid-cap", "code": "ingestion_fetch_failed", "kept_previous": True}
        ]
        after = store.collection.get(ids=before["ids"])
        assert after["metadatas"] == before["metadatas"]  # old fetched_on untouched
        assert store.count() == 47
        warning = [a for a in await _alerts(db_session) if a.code == "ingestion_fetch_failed"]
        assert warning and warning[-1].severity == "warning"
        # other sources still refreshed
        other = store.collection.get(ids=list(store.get_hashes("hdfc-elss")))["metadatas"]
        assert {m["fetched_on"] for m in other} == {"2026-12-01"}

    async def test_parse_empty_keeps_previous_chunks(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        fetcher.overrides["hdfc-small-cap"] = None
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "succeeded_with_failures"
        assert len(store.get_hashes("hdfc-small-cap")) == 9


class TestFetchFailureResilience:
    """Task 1.6: edge-cases 1.1, 1.2, 1.3, 1.6, C.4."""

    @pytest.mark.parametrize(
        "reason",
        [
            FetchFailureReason.HTTP_ERROR,
            FetchFailureReason.NON_HTML,
            FetchFailureReason.REDIRECT_LOOP,
            FetchFailureReason.ROBOTS_UNREACHABLE,
        ],
    )
    async def test_any_fetch_failure_keeps_previous_chunks(
        self, db_session, fetcher, embedder, store, clock, reason
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        snapshot = store.collection.get(ids=list(store.get_hashes("hdfc-elss")))
        fetcher.overrides["hdfc-elss"] = reason
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)

        assert result.status == "succeeded_with_failures"
        assert store.collection.get(ids=snapshot["ids"]) == snapshot  # untouched, old fetched_on
        query = select(CorpusChunk).where(CorpusChunk.scheme_id == "hdfc-elss")
        rows = (await db_session.execute(query)).scalars()
        assert {r.fetched_on.isoformat() for r in rows} == {"2026-11-24"}

    async def test_failed_sources_do_not_stop_the_others(
        self, db_session, fetcher, embedder, store, clock
    ):
        """Edge-case 1.1: the other schemes (and help pages) still ingest."""
        await _run(db_session, fetcher, embedder, store, clock)
        fetcher.overrides["hdfc-large-cap"] = FetchFailureReason.HTTP_ERROR
        fetcher.overrides["hdfc-mid-cap"] = None
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert {f["scheme_id"] for f in result.summary["sources_failed"]} == {
            "hdfc-large-cap",
            "hdfc-mid-cap",
        }
        assert len(result.summary["sources_unchanged"]) == 5

    async def test_all_sources_failing_on_first_run_is_loud(
        self, db_session, fetcher, embedder, store, clock
    ):
        """Edge-case 1.2: never produce a silently empty corpus."""
        for s in REGISTRY.active_sources():
            fetcher.overrides[s.scheme_id] = FetchFailureReason.NETWORK_ERROR
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "failed" and store.count() == 0
        errors = [a for a in await _alerts(db_session) if a.severity == "error"]
        assert len(errors) == 7

    async def test_fetch_failure_and_parse_empty_have_distinct_signatures(
        self, db_session, fetcher, embedder, store, clock
    ):
        """Edge-cases 1.3/1.6, C.4: separate codes, never merged."""
        await _run(db_session, fetcher, embedder, store, clock)
        fetcher.overrides["hdfc-large-cap"] = FetchFailureReason.NON_HTML
        fetcher.overrides["hdfc-mid-cap"] = None
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)
        codes = {f["scheme_id"]: f["code"] for f in result.summary["sources_failed"]}
        assert codes == {
            "hdfc-large-cap": "ingestion_fetch_failed",
            "hdfc-mid-cap": "ingestion_parse_empty",
        }

    async def test_each_failure_raises_an_alert_linked_to_the_run(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        fetcher.overrides["hdfc-small-cap"] = FetchFailureReason.TIMEOUT
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)
        alert = next(a for a in await _alerts(db_session) if a.code == "ingestion_fetch_failed")
        assert alert.run_id == result.run_id and "hdfc-small-cap" in alert.message
        assert "previous chunks kept" in alert.message

    async def test_recovery_refreshes_fetched_on_again(
        self, db_session, fetcher, embedder, store, clock
    ):
        await _run(db_session, fetcher, embedder, store, clock)
        fetcher.overrides["hdfc-mid-cap"] = FetchFailureReason.TIMEOUT
        clock.advance(timedelta(days=7))
        await _run(db_session, fetcher, embedder, store, clock)
        del fetcher.overrides["hdfc-mid-cap"]
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "succeeded"
        metas = store.collection.get(ids=list(store.get_hashes("hdfc-mid-cap")))["metadatas"]
        assert {m["fetched_on"] for m in metas} == {"2026-12-08"}

    async def test_partial_parse_keeps_vanished_sections_and_alerts(
        self, db_session, fetcher, embedder, store, clock
    ):
        """Edge-case 1.3: a layout change drops a section; its chunk must survive, with an alert."""
        await _run(db_session, fetcher, embedder, store, clock)
        page = _drop_keys(_data("hdfc-large-cap"), "benchmark_name", "benchmark")
        fetcher.overrides["hdfc-large-cap"] = page
        clock.advance(timedelta(days=7))
        result = await _run(db_session, fetcher, embedder, store, clock)

        assert result.summary["sections_lost"] == {"hdfc-large-cap": ["benchmark"]}
        assert result.status == "succeeded_with_failures"
        assert store.count() == 47  # nothing deleted
        where = {"$and": [{"scheme_id": "hdfc-large-cap"}, {"section_key": "benchmark"}]}
        kept = store.collection.get(where=where)
        assert kept["metadatas"][0]["fetched_on"] == "2026-11-24"  # old date, not refreshed
        lost = [a for a in await _alerts(db_session) if a.code == "ingestion_section_lost"]
        assert len(lost) == 1 and "benchmark" in lost[0].message

    async def test_unexpected_error_in_one_source_does_not_stop_the_run(
        self, db_session, fetcher, embedder, store, clock, monkeypatch
    ):
        from src.ingestion import pipeline

        real = pipeline.chunk_source

        def flaky(source, page, **kw):
            if source.scheme_id == "hdfc-mid-cap":
                raise RuntimeError("parser bug")
            return real(source, page, **kw)

        monkeypatch.setattr(pipeline, "chunk_source", flaky)
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "failed"  # first run: loud
        assert store.count() == 47 - 9  # every other source was still ingested
        assert any(a.code == "ingestion_source_error" for a in await _alerts(db_session))


class TestFatalConditions:
    async def test_embedding_model_down_fails_run_and_stops(
        self, db_session, fetcher, store, clock
    ):
        class Down(FakeEmbedder):
            def embed_passages(self, texts):
                raise EmbeddingUnavailable("model not loadable")

        result = await _run(db_session, fetcher, Down(), store, clock)
        assert result.status == "failed"
        assert len(fetcher.fetched) == 1  # stopped at the first source
        assert store.count() == 0
        assert any(a.code == "embedding_unavailable" for a in await _alerts(db_session))

    async def test_model_mismatch_refuses_to_run_and_releases_lock(
        self, db_session, fetcher, store, clock
    ):
        await _run(db_session, fetcher, FakeEmbedder(), store, clock)

        class Other(FakeEmbedder):
            @property
            def identity(self):
                ident = super().identity
                return type(ident)("another-model", ident.revision, ident.dimension)

        fetcher.fetched.clear()
        with pytest.raises(EmbeddingModelMismatch):
            await _run(db_session, fetcher, Other(), store, clock)
        assert fetcher.fetched == []  # refused before fetching anything
        runs = (
            (await db_session.execute(select(PipelineRun).order_by(PipelineRun.started_at)))
            .scalars()
            .all()
        )
        assert runs[-1].status == "failed"
        assert any(a.code == "embedding_model_mismatch" for a in await _alerts(db_session))
        # lock is free again
        clock.advance(timedelta(minutes=1))
        assert (await start_run(db_session, "ingestion", "manual", clock=clock)).status == "running"


class TestRunLock:
    async def test_second_concurrent_run_is_refused(
        self, db_session, fetcher, embedder, store, clock
    ):
        await start_run(db_session, "ingestion", "scheduled", clock=clock)
        with pytest.raises(PipelineBusy):
            await _run(db_session, fetcher, embedder, store, clock)
        assert fetcher.fetched == [] and store.count() == 0

    async def test_lock_is_released_after_a_run(self, db_session, fetcher, embedder, store, clock):
        await _run(db_session, fetcher, embedder, store, clock)
        clock.advance(timedelta(minutes=5))
        result = await _run(db_session, fetcher, embedder, store, clock)
        assert result.status == "succeeded"


def _patch_exit_load(data: dict) -> dict:
    """Change an exit-load value inside the page record, wherever the page keeps it."""
    changed = {"done": False}

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "exit_load" and isinstance(v, str) and not changed["done"]:
                    node[k] = v + " (revised)"
                    changed["done"] = True
                else:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    assert changed["done"], "fixture has no exit_load string to patch"
    return data


def _drop_keys(data: dict, *keys: str) -> dict:
    """Remove every occurrence of *keys* from the page record (simulates a layout change)."""
    data = copy.deepcopy(data)
    hits = {"n": 0}

    def walk(node):
        if isinstance(node, dict):
            for key in keys:
                if key in node:
                    del node[key]
                    hits["n"] += 1
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    assert hits["n"], f"fixture has none of {keys!r}"
    return data
