"""Embedder, model guard and embedding pipeline (task 1.3). No model download."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from src.core import embedder as emb
from src.core.config import settings
from src.core.db import CorpusChunk, SourceRegistry
from src.core.embedder import (
    QUERY_INSTRUCTION,
    EmbeddingUnavailable,
    FakeEmbedder,
    FastEmbedEmbedder,
)
from src.core.vector_store import Chunk, EmbeddingModelMismatch, VectorStore
from src.ingestion.embedding import PREVIEW_CHARS, embed_and_store


def _chunk(cid: str, text: str, scheme: str = "s1") -> Chunk:
    return Chunk(
        chunk_id=cid,
        scheme_id=scheme,
        source_url="https://groww.in/mutual-funds/x",
        document_type="scheme_page",
        fetched_on=date(2026, 11, 24),
        content_hash=f"h-{cid}",
        text=text,
        section_key="exit_load",
    )


def _norm(v):
    return math.sqrt(sum(x * x for x in v))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


class TestFakeEmbedder:
    def test_vectors_are_unit_length_and_right_size(self):
        (v,) = FakeEmbedder().embed_passages(["exit load is 1%"])
        assert len(v) == settings.embedding_dimensions == 768
        assert _norm(v) == pytest.approx(1.0)

    def test_deterministic(self):
        assert FakeEmbedder().embed_passages(["a b"]) == FakeEmbedder().embed_passages(["a b"])

    def test_query_carries_instruction_and_passage_does_not(self):
        f = FakeEmbedder()
        text = "what is the exit load"
        assert f.embed_query(text) == f._vector(QUERY_INSTRUCTION + text)
        assert f.embed_passages([text])[0] == f._vector(text)
        assert f.embed_query(text) != f.embed_passages([text])[0]

    def test_related_texts_score_higher_than_unrelated(self):
        f = FakeEmbedder()
        q = f.embed_query("exit load")
        near, far = f.embed_passages(["exit load is 1 percent", "fund manager since 2019"])
        assert _dot(q, near) > _dot(q, far)


class _FakeTextEmbedding:
    """Stands in for fastembed.TextEmbedding."""

    seen: list[str] = []

    def __init__(self, name, cache_dir=None, local_files_only=False):
        self.model = type("M", (), {"_model_dir": Path("cache/snapshots/rev-1")})()

    def get_embedding_size(self, name):
        return 4

    def embed(self, texts, batch_size=16):
        _FakeTextEmbedding.seen.extend(texts)
        return ([2.0, 0.0, 0.0, 0.0] for _ in texts)


@pytest.fixture
def fake_fastembed(monkeypatch):
    import fastembed

    _FakeTextEmbedding.seen = []
    monkeypatch.setattr(fastembed, "TextEmbedding", _FakeTextEmbedding)
    return _FakeTextEmbedding


class TestFastEmbedEmbedder:
    def _make(self, **kw):
        args = {"model": "m", "revision": "rev-1", "dimension": 4, "cache_dir": "x"}
        return FastEmbedEmbedder(**{**args, **kw})

    def test_query_prefix_only_on_queries_and_output_normalised(self, fake_fastembed):
        e = self._make()
        passage = e.embed_passages(["exit load"])[0]
        query = e.embed_query("exit load")
        assert fake_fastembed.seen == ["exit load", QUERY_INSTRUCTION + "exit load"]
        assert passage == [1.0, 0.0, 0.0, 0.0]
        assert _norm(query) == pytest.approx(1.0)

    def test_empty_input_does_not_load_the_model(self, fake_fastembed):
        assert self._make().embed_passages([]) == []

    def test_revision_mismatch_refuses(self, fake_fastembed):
        with pytest.raises(EmbeddingUnavailable, match="pinned"):
            self._make(revision="other").embed_passages(["x"])

    def test_dimension_mismatch_refuses(self, fake_fastembed):
        with pytest.raises(EmbeddingUnavailable, match="dimensions"):
            self._make(dimension=768).embed_passages(["x"])

    def test_load_failure_is_embedding_unavailable_with_no_fallback(self, monkeypatch):
        import fastembed

        def boom(*a, **k):
            raise OSError("no network")

        monkeypatch.setattr(fastembed, "TextEmbedding", boom)
        with pytest.raises(EmbeddingUnavailable, match="cannot load"):
            self._make().embed_query("x")


class TestModelGuard:
    def test_new_collection_is_stamped_and_reopens(self, tmp_path):
        a = VectorStore(persist_dir=str(tmp_path), collection_name="guard_test")
        a.bind_model("bge", "r1", 768)
        assert a.collection.metadata["embedding_model"] == "bge"
        b = VectorStore(persist_dir=str(tmp_path), collection_name="guard_test")
        b.bind_model("bge", "r1", 768)  # same model: fine

    def test_mismatch_on_populated_collection_refuses(self, tmp_path):
        a = VectorStore(persist_dir=str(tmp_path), collection_name="guard_test")
        a.bind_model("bge", "r1", 4)
        a.upsert([_chunk("a", "t")], [[1.0, 0.0, 0.0, 0.0]])
        for model, rev, dim in [("other", "r1", 4), ("bge", "r2", 4), ("bge", "r1", 8)]:
            b = VectorStore(persist_dir=str(tmp_path), collection_name="guard_test")
            with pytest.raises(EmbeddingModelMismatch) as err:
                b.bind_model(model, rev, dim)
            assert err.value.code == "embedding_model_mismatch"
        assert a.count() == 1  # nothing was dropped

    def test_empty_unguarded_collection_is_adopted(self, tmp_path):
        VectorStore(persist_dir=str(tmp_path), collection_name="guard_test").count()
        b = VectorStore(persist_dir=str(tmp_path), collection_name="guard_test")
        b.bind_model("bge", "r1", 768)
        assert b.collection.metadata["embedding_revision"] == "r1"
        assert b.collection.metadata["hnsw:space"] == "cosine"


class TestEmbedAndStore:
    async def test_stores_vectors_and_metadata_with_passage_path_only(self):
        long_text = "word " * 300
        store = VectorStore.in_memory("t_pipeline")
        f = FakeEmbedder()
        n = await embed_and_store(
            [_chunk("a", "exit load 1 percent"), _chunk("b", long_text)], f, store
        )
        assert n == 2 and store.count() == 2
        assert f.passage_calls == [["exit load 1 percent", long_text]]
        assert f.query_calls == []
        hit = store.query(f.embed_query("exit load"), top_k=1)[0]
        assert hit.chunk_id == "a"
        assert store.collection.metadata["embedding_model"] == "fake-embedder"

    async def test_failure_leaves_previous_chunks_untouched(self):
        store = VectorStore.in_memory("t_atomic")
        await embed_and_store([_chunk("old", "old text")], FakeEmbedder(), store)

        class Boom(FakeEmbedder):
            def embed_passages(self, texts):
                raise EmbeddingUnavailable("mid-batch")

        with pytest.raises(EmbeddingUnavailable):
            await embed_and_store([_chunk("old", "new text"), _chunk("n", "x")], Boom(), store)
        assert store.count() == 1
        assert store.collection.get(ids=["old"])["documents"] == ["old text"]

    async def test_wrong_model_collection_is_refused_before_embedding(self):
        store = VectorStore.in_memory("t_guard")
        await embed_and_store([_chunk("a", "t")], FakeEmbedder(), store)

        class Other(FakeEmbedder):
            @property
            def identity(self):
                return emb.ModelIdentity("another-model", "x", 768)

            def embed_passages(self, texts):
                raise AssertionError("must not embed")

        with pytest.raises(EmbeddingModelMismatch):
            await embed_and_store([_chunk("b", "t")], Other(), store)

    async def test_sql_mirror_has_512_char_preview_and_is_idempotent(self, db_session):
        long_text = "word " * 300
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
        for _ in range(2):
            await embed_and_store(
                [_chunk("b", long_text)], FakeEmbedder(), VectorStore.in_memory("t_sql"), db_session
            )
        rows = (await db_session.execute(select(CorpusChunk))).scalars().all()
        assert len(rows) == 1
        assert rows[0].text_preview == long_text[:PREVIEW_CHARS]
        assert len(rows[0].text_preview) == 512
        assert rows[0].section_key == "exit_load" and rows[0].content_hash == "h-b"


def _model_cached() -> bool:
    root = Path(settings.embedding_cache_dir) / "models--Qdrant--bge-base-en-v1.5-onnx-Q"
    return (root / "snapshots" / settings.embedding_model_revision).exists()


@pytest.mark.skipif(not _model_cached(), reason="BGE model not cached; run scripts/llm_smoke.py")
def test_real_bge_model():
    e = FastEmbedEmbedder(local_files_only=True)
    passages = e.embed_passages(["Exit load: 1% if redeemed within 1 year.", "Fund manager: A B."])
    query = e.embed_query("what is the exit load?")
    assert len(passages[0]) == 768
    assert _norm(passages[0]) == pytest.approx(1.0, abs=1e-5)
    assert _dot(query, passages[0]) > _dot(query, passages[1])
