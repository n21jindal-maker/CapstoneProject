"""
vector_store.py — ChromaDB wrapper for the shared corpus.

Phase 0 deliverable: a running, queryable (empty) vector store. Phase 1 fills it
via the ingestion pipeline and reads it via the RAG retriever.

Chunk metadata mirrors architecture §5.1 CORPUS_CHUNK:
    scheme_id, source_url, document_type, fetched_on (ISO date), content_hash

Embeddings are always supplied by the caller (embedder module), never computed
by Chroma, so no embedding model is downloaded implicitly.

Usage
-----
    from src.core.vector_store import vector_store

    vector_store.upsert([Chunk(...)], embeddings)
    hits = vector_store.query(query_embedding, top_k=5)
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import date
from typing import Any

import chromadb
from chromadb.api.models.Collection import Collection

from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)


class EmbeddingModelMismatch(RuntimeError):  # noqa: N818
    """The collection holds vectors from a different model (``embedding_model_mismatch``)."""

    code = "embedding_model_mismatch"


_GUARD_KEYS = ("embedding_model", "embedding_revision", "embedding_dimension")


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    scheme_id: str
    source_url: str
    document_type: str
    fetched_on: date
    content_hash: str
    text: str
    section_key: str = ""
    chunk_index: int = 0
    as_of: date | None = None  # source's own as-of date (e.g. expense ratio); not hashed
    source_fields: tuple[str, ...] = ()  # JSON paths the text was built from


def _metadata(c: Chunk) -> dict[str, Any]:
    return {
        "scheme_id": c.scheme_id,
        "source_url": c.source_url,
        "document_type": c.document_type,
        "fetched_on": c.fetched_on.isoformat(),
        "content_hash": c.content_hash,
        "section_key": c.section_key,
        "chunk_index": c.chunk_index,
        "source_fields": ",".join(c.source_fields),
        # Chroma metadata cannot hold None, so as_of is omitted when unknown.
        **({"as_of": c.as_of.isoformat()} if c.as_of else {}),
    }


@dataclass(frozen=True)
class Hit:
    chunk_id: str
    text: str
    score: float  # cosine similarity in [0, 1]; higher is more similar
    metadata: dict[str, Any]


class VectorStore:
    def __init__(self, persist_dir: str | None = None, collection_name: str | None = None) -> None:
        self._persist_dir = persist_dir
        self._collection_name = collection_name or settings.chroma_collection_name
        self._client: Any = None
        self._collection: Collection | None = None
        self._guard: dict[str, Any] | None = None

    def bind_model(self, model: str, revision: str, dimension: int) -> None:
        """
        Model guard (arch §6.1): record which embedding model this collection holds.

        Call before the first use.  A new (or still-empty) collection is stamped with the
        model; an existing collection made by a different model raises
        ``EmbeddingModelMismatch``, because vectors from different models are not comparable.
        """
        self._guard = {
            "embedding_model": model,
            "embedding_revision": revision,
            "embedding_dimension": dimension,
        }
        self._collection = None  # re-resolve under the guard
        _ = self.collection

    @classmethod
    def in_memory(cls, collection_name: str = "test_corpus") -> VectorStore:
        """Ephemeral store for tests — nothing is written to disk."""
        store = cls(collection_name=collection_name)
        store._client = chromadb.EphemeralClient()
        # EphemeralClient instances share state in-process; start each store clean.
        with contextlib.suppress(Exception):  # collection may not exist yet
            store._client.delete_collection(collection_name)
        return store

    @property
    def collection(self) -> Collection:
        if self._collection is None:
            if self._client is None:
                self._client = chromadb.PersistentClient(
                    path=self._persist_dir or settings.chroma_persist_dir
                )
            self._collection = self._open_collection()
            log.info("vector_store_ready", collection=self._collection_name)
        return self._collection

    def _open_collection(self) -> Collection:
        metadata: dict[str, Any] = {"hnsw:space": "cosine", **(self._guard or {})}
        collection = self._client.get_or_create_collection(
            name=self._collection_name, embedding_function=None, metadata=metadata
        )
        if self._guard is None:
            return collection
        existing = collection.metadata or {}
        if all(existing.get(k) == v for k, v in self._guard.items()):
            return collection
        if collection.count() == 0:
            # Empty (e.g. made before the guard existed): safe to recreate under the guard.
            self._client.delete_collection(self._collection_name)
            return self._client.create_collection(
                name=self._collection_name, embedding_function=None, metadata=metadata
            )
        found = {k: existing.get(k) for k in _GUARD_KEYS}
        log.error("embedding_model_mismatch", expected=self._guard, found=found)
        raise EmbeddingModelMismatch(
            f"collection {self._collection_name!r} was built with {found}, "
            f"configured model is {self._guard}; re-embed into a fresh collection"
        )

    def count(self) -> int:
        return self.collection.count()

    def upsert(self, chunks: list[Chunk], embeddings: list[list[float]]) -> None:
        if len(chunks) != len(embeddings):
            raise ValueError(
                f"chunks ({len(chunks)}) and embeddings ({len(embeddings)}) length mismatch"
            )
        if not chunks:
            return
        self.collection.upsert(
            ids=[c.chunk_id for c in chunks],
            embeddings=embeddings,
            documents=[c.text for c in chunks],
            metadatas=[_metadata(c) for c in chunks],
        )

    def update_metadata(self, chunks: list[Chunk]) -> None:
        """
        Refresh metadata (``fetched_on``, ``as_of``, ...) of chunks already stored, without
        touching their text or embedding.  ``as_of`` is cleared when the chunk no longer has one.
        """
        if not chunks:
            return
        self.collection.update(
            ids=[c.chunk_id for c in chunks],
            metadatas=[{"as_of": None, **_metadata(c)} for c in chunks],
        )

    def delete_ids(self, chunk_ids: list[str]) -> None:
        if chunk_ids:
            self.collection.delete(ids=chunk_ids)

    def get_hashes(self, scheme_id: str) -> dict[str, str]:
        """Return {chunk_id: content_hash} for a scheme (for diff-based re-embedding)."""
        res = self.collection.get(where={"scheme_id": scheme_id}, include=["metadatas"])
        return {
            cid: meta["content_hash"]
            for cid, meta in zip(res["ids"], res["metadatas"] or [], strict=True)
        }

    def get_section_keys(self, scheme_id: str) -> dict[str, str]:
        """Return {chunk_id: section_key} for a scheme."""
        res = self.collection.get(where={"scheme_id": scheme_id}, include=["metadatas"])
        return {
            cid: meta.get("section_key", "")
            for cid, meta in zip(res["ids"], res["metadatas"] or [], strict=True)
        }

    def query(
        self,
        embedding: list[float],
        top_k: int | None = None,
        scheme_id: str | None = None,
        where: dict[str, Any] | None = None,
    ) -> list[Hit]:
        """
        Nearest chunks to *embedding*, best first. Empty list if the store is empty.

        ``where`` is a Chroma metadata filter and takes precedence over ``scheme_id``.
        """
        if self.count() == 0:
            return []
        res = self.collection.query(
            query_embeddings=[embedding],
            n_results=top_k or settings.rag_top_k,
            where=where or ({"scheme_id": scheme_id} if scheme_id else None),
            include=["documents", "metadatas", "distances"],
        )
        return [
            Hit(chunk_id=cid, text=doc, score=1.0 - dist, metadata=dict(meta))
            for cid, doc, meta, dist in zip(
                res["ids"][0],
                res["documents"][0],
                res["metadatas"][0],
                res["distances"][0],
                strict=True,
            )
        ]

    def delete_scheme(self, scheme_id: str) -> None:
        self.collection.delete(where={"scheme_id": scheme_id})

    def heartbeat(self) -> bool:
        """True if the store is reachable and the collection is usable."""
        try:
            self.collection.count()
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("vector_store_unreachable", error=str(exc))
            return False


#: Module-level singleton (persistent, lazily connected)
vector_store = VectorStore()
