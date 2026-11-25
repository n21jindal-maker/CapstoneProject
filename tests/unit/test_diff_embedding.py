"""Diff-based re-embedding (task 1.4; edge-cases 1.4, 1.9)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import select

from src.core.db import CorpusChunk, SourceRegistry
from src.core.embedder import EmbeddingUnavailable, FakeEmbedder
from src.core.vector_store import Chunk, EmbeddingModelMismatch, VectorStore
from src.ingestion.embedding import diff_chunks, embed_and_store, sync_scheme

DAY1, DAY2 = date(2026, 11, 24), date(2026, 12, 1)


def _chunk(section: str, text: str, fetched_on: date = DAY1, scheme: str = "s1", **kw) -> Chunk:
    return Chunk(
        chunk_id=f"{scheme}-{section}",
        scheme_id=scheme,
        source_url="https://groww.in/mutual-funds/x",
        document_type="scheme_page",
        fetched_on=fetched_on,
        content_hash=f"hash:{text}",
        text=text,
        section_key=section,
        **kw,
    )


def _base() -> list[Chunk]:
    return [
        _chunk("exit_load", "Exit load 1%"),
        _chunk("expense_ratio", "Expense ratio 0.99%", as_of=date(2026, 10, 31)),
        _chunk("benchmark", "Benchmark NIFTY 100"),
    ]


@pytest.fixture
def store() -> VectorStore:
    return VectorStore.in_memory("t_diff")


class TestDiffChunks:
    def test_classifies_added_changed_unchanged_removed(self):
        stored = {"s1-exit_load": "hash:Exit load 1%", "s1-benchmark": "old", "s1-gone": "x"}
        diff = diff_chunks(stored, _base())
        assert [c.section_key for c in diff.added] == ["expense_ratio"]
        assert [c.section_key for c in diff.changed] == ["benchmark"]
        assert [c.section_key for c in diff.unchanged] == ["exit_load"]
        assert diff.removed_ids == ("s1-gone",)

    def test_first_run_everything_is_added(self):
        diff = diff_chunks({}, _base())
        assert len(diff.added) == 3 and not diff.changed and not diff.removed_ids


class TestSyncScheme:
    async def test_first_run_embeds_everything(self, store):
        f = FakeEmbedder()
        diff = await sync_scheme("s1", _base(), f, store)
        assert len(diff.added) == 3 and store.count() == 3
        assert [len(b) for b in f.passage_calls] == [3]

    async def test_identical_rerun_makes_no_embedding_call(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        f = FakeEmbedder()
        diff = await sync_scheme("s1", _base(), f, store)
        assert diff.is_unchanged and f.passage_calls == []  # edge-case 1.4
        assert store.count() == 3

    async def test_unchanged_chunks_get_fetched_on_refreshed_without_reembedding(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        before = store.collection.get(include=["embeddings"])
        vec_before = {i: list(v) for i, v in zip(before["ids"], before["embeddings"], strict=True)}

        f = FakeEmbedder()
        later = [replace(c, fetched_on=DAY2) for c in _base()]
        await sync_scheme("s1", later, f, store)

        assert f.passage_calls == []
        got = store.collection.get(include=["metadatas", "embeddings"])
        assert {m["fetched_on"] for m in got["metadatas"]} == {DAY2.isoformat()}
        for cid, vec in zip(got["ids"], got["embeddings"], strict=True):
            assert list(vec) == pytest.approx(vec_before[cid])

    async def test_as_of_change_updates_metadata_but_never_reembeds(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        f = FakeEmbedder()
        new = [
            replace(c, as_of=date(2026, 11, 30)) if c.section_key == "expense_ratio" else c
            for c in _base()
        ]
        await sync_scheme("s1", new, f, store)
        assert f.passage_calls == []
        meta = store.collection.get(ids=["s1-expense_ratio"])["metadatas"][0]
        assert meta["as_of"] == "2026-11-30"

    async def test_as_of_dropped_is_cleared(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        new = [replace(c, as_of=None) for c in _base()]
        await sync_scheme("s1", new, FakeEmbedder(), store)
        assert "as_of" not in store.collection.get(ids=["s1-expense_ratio"])["metadatas"][0]

    async def test_only_changed_and_added_chunks_are_embedded(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        f = FakeEmbedder()
        new = [
            _chunk("exit_load", "Exit load 1%"),  # unchanged
            _chunk("expense_ratio", "Expense ratio 0.85%"),  # changed
            _chunk("benchmark", "Benchmark NIFTY 100"),  # unchanged
            _chunk("tax", "Tax 20%"),  # added
        ]
        diff = await sync_scheme("s1", new, f, store)
        assert f.passage_calls == [["Expense ratio 0.85%", "Tax 20%"]] or f.passage_calls == [
            ["Tax 20%", "Expense ratio 0.85%"]
        ]
        assert (len(diff.added), len(diff.changed), len(diff.unchanged)) == (1, 1, 2)
        got = store.collection.get(ids=["s1-expense_ratio"])
        assert got["documents"] == ["Expense ratio 0.85%"]
        assert got["metadatas"][0]["content_hash"] == "hash:Expense ratio 0.85%"
        # the changed chunk now retrieves by its new text
        top = store.query(FakeEmbedder().embed_passages(["Expense ratio 0.85%"])[0], top_k=1)[0]
        assert top.chunk_id == "s1-expense_ratio"

    async def test_chunk_gone_from_a_section_that_remains_is_deleted(self, store):
        two = [_chunk("faq", "part one"), replace(_chunk("faq", "part two"), chunk_id="s1-faq-1")]
        await sync_scheme("s1", two, FakeEmbedder(), store)
        diff = await sync_scheme("s1", two[:1], FakeEmbedder(), store)  # section packs smaller
        assert diff.removed_ids == ("s1-faq-1",) and diff.lost_sections == ()
        assert store.collection.get(ids=["s1-faq-1"])["ids"] == []

    async def test_whole_section_vanishing_keeps_its_chunk_with_old_fetched_on(self, store):
        """Edge-case 1.3: a partial parse must not silently delete facts."""
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        page = [replace(c, fetched_on=DAY2) for c in _base()[:2]]  # benchmark section vanished
        diff = await sync_scheme("s1", page, FakeEmbedder(), store)
        assert diff.lost_sections == ("benchmark",) and diff.removed_ids == ()
        assert not diff.is_unchanged
        kept = store.collection.get(ids=["s1-benchmark"], include=["documents", "metadatas"])
        assert kept["documents"] == ["Benchmark NIFTY 100"]
        assert kept["metadatas"][0]["fetched_on"] == DAY1.isoformat()  # not refreshed
        assert store.count() == 3

    async def test_other_schemes_are_never_touched(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        other = [_chunk("exit_load", "Other exit", scheme="s2")]
        await sync_scheme("s2", other, FakeEmbedder(), store)
        await sync_scheme("s1", _base()[:1], FakeEmbedder(), store)
        assert store.collection.get(ids=["s2-exit_load"])["ids"] == ["s2-exit_load"]

    async def test_embedding_failure_leaves_scheme_exactly_as_before(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        snapshot = store.collection.get(include=["documents", "metadatas"])

        class Boom(FakeEmbedder):
            def embed_passages(self, texts):
                raise EmbeddingUnavailable("throttled mid-batch")

        new = [
            _chunk("exit_load", "Exit load 2%", fetched_on=DAY2),  # changed
            _chunk(
                "expense_ratio", "Expense ratio 0.99%", fetched_on=DAY2, as_of=date(2026, 10, 31)
            ),
            _chunk("tax", "Tax 20%", fetched_on=DAY2),  # added; benchmark would be removed
        ]
        with pytest.raises(EmbeddingUnavailable):
            await sync_scheme("s1", new, Boom(), store)
        after = store.collection.get(include=["documents", "metadatas"])
        assert after == snapshot  # nothing written, nothing deleted, fetched_on not refreshed

    async def test_empty_chunk_list_is_refused(self, store):
        await sync_scheme("s1", _base(), FakeEmbedder(), store)
        with pytest.raises(ValueError):
            await sync_scheme("s1", [], FakeEmbedder(), store)
        assert store.count() == 3  # a failed parse must not wipe the scheme

    async def test_chunk_from_another_scheme_is_refused(self, store):
        with pytest.raises(ValueError):
            await sync_scheme("s1", [_chunk("x", "t", scheme="s2")], FakeEmbedder(), store)

    async def test_model_mismatch_is_refused(self, store):
        await embed_and_store(_base(), FakeEmbedder(dimension=768), store)

        class Other(FakeEmbedder):
            @property
            def identity(self):
                return replace(super().identity, model="other-model")

        with pytest.raises(EmbeddingModelMismatch):
            await sync_scheme("s1", _base(), Other(), store)

    async def test_sql_mirror_follows_the_diff(self, store, db_session):
        db_session.add(
            SourceRegistry(
                scheme_id="s1",
                scheme_name="S1",
                source_url="u",
                document_type="scheme_page",
                domain="groww.in",
            )
        )
        await db_session.commit()
        await sync_scheme("s1", _base(), FakeEmbedder(), store, db_session)
        new = [
            _chunk("exit_load", "Exit load 1%", fetched_on=DAY2),  # unchanged, refreshed
            _chunk("expense_ratio", "Expense ratio 0.85%", fetched_on=DAY2),  # changed
        ]  # benchmark section vanished: kept, with its old fetched_on
        await sync_scheme("s1", new, FakeEmbedder(), store, db_session)

        rows = {r.section_key: r for r in (await db_session.execute(select(CorpusChunk))).scalars()}
        assert set(rows) == {"exit_load", "expense_ratio", "benchmark"}
        assert rows["benchmark"].fetched_on == DAY1
        assert rows["exit_load"].fetched_on == DAY2
        assert rows["expense_ratio"].text_preview == "Expense ratio 0.85%"
        assert rows["expense_ratio"].as_of is None
