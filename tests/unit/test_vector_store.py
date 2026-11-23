"""Tests for the ChromaDB vector store wrapper (Phase 0, task 0.4)."""

from __future__ import annotations

from datetime import date

import pytest

from src.core.vector_store import Chunk, VectorStore


@pytest.fixture
def store() -> VectorStore:
    return VectorStore.in_memory("test_vector_store")


def _chunk(cid: str, scheme: str = "hdfc-large-cap", h: str = "h1") -> Chunk:
    return Chunk(
        chunk_id=cid,
        scheme_id=scheme,
        source_url=f"https://groww.in/mutual-funds/{scheme}",
        document_type="scheme_page",
        fetched_on=date(2026, 11, 21),
        content_hash=h,
        text=f"text for {cid}",
    )


class TestEmptyStore:
    def test_is_reachable_and_empty(self, store):
        assert store.heartbeat() is True
        assert store.count() == 0

    def test_query_on_empty_store_returns_no_hits(self, store):
        assert store.query([0.1, 0.2, 0.3]) == []


class TestUpsertAndQuery:
    def test_roundtrip_returns_nearest_first_with_metadata(self, store):
        store.upsert(
            [_chunk("a"), _chunk("b")],
            [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        )
        hits = store.query([1.0, 0.0, 0.0], top_k=2)
        assert [h.chunk_id for h in hits] == ["a", "b"]
        assert hits[0].score == pytest.approx(1.0)
        assert hits[0].metadata["fetched_on"] == "2026-11-21"
        assert hits[0].metadata["scheme_id"] == "hdfc-large-cap"

    def test_upsert_same_id_replaces_not_duplicates(self, store):
        store.upsert([_chunk("a", h="old")], [[1.0, 0.0]])
        store.upsert([_chunk("a", h="new")], [[1.0, 0.0]])
        assert store.count() == 1
        assert store.get_hashes("hdfc-large-cap") == {"a": "new"}

    def test_length_mismatch_raises(self, store):
        with pytest.raises(ValueError):
            store.upsert([_chunk("a")], [])

    def test_empty_upsert_is_noop(self, store):
        store.upsert([], [])
        assert store.count() == 0

    def test_scheme_filter(self, store):
        store.upsert(
            [_chunk("a", "hdfc-large-cap"), _chunk("b", "hdfc-mid-cap")],
            [[1.0, 0.0], [1.0, 0.0]],
        )
        hits = store.query([1.0, 0.0], scheme_id="hdfc-mid-cap")
        assert [h.chunk_id for h in hits] == ["b"]

    def test_delete_scheme(self, store):
        store.upsert(
            [_chunk("a", "hdfc-large-cap"), _chunk("b", "hdfc-mid-cap")],
            [[1.0, 0.0], [0.0, 1.0]],
        )
        store.delete_scheme("hdfc-large-cap")
        assert store.count() == 1
