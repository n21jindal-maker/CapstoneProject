"""
embedding.py — embed chunks and store them (task 1.3).

Embeddings and metadata go to the vector store; the SQL ``corpus_chunk`` table gets
the same metadata plus a 512-character text preview (arch §6.1, §5.3).

All chunks are embedded *before* anything is written, so a mid-batch embedding
failure leaves previously stored chunks untouched (edge-case 1.9).

``sync_scheme`` (task 1.4) is the diff-based update used on every run: it compares each
chunk's ``content_hash`` with the stored one and embeds only changed or added chunks.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import CorpusChunk
from src.core.embedder import Embedder, EmbeddingUnavailable
from src.core.logging import get_logger
from src.core.vector_store import Chunk, VectorStore

log = get_logger(__name__)

PREVIEW_CHARS = 512


def to_sql_row(chunk: Chunk) -> CorpusChunk:
    """SQL mirror of a chunk: metadata plus a 512-character preview, no embedding."""
    return CorpusChunk(
        chunk_id=chunk.chunk_id,
        scheme_id=chunk.scheme_id,
        section_key=chunk.section_key,
        source_url=chunk.source_url,
        document_type=chunk.document_type,
        fetched_on=chunk.fetched_on,
        content_hash=chunk.content_hash,
        chunk_index=chunk.chunk_index,
        text_preview=chunk.text[:PREVIEW_CHARS],
        as_of=chunk.as_of,
        source_fields=list(chunk.source_fields) or None,
    )


def embed_chunks(chunks: Sequence[Chunk], embedder: Embedder) -> list[list[float]]:
    """Passage-embed every chunk, as written (no query instruction)."""
    vectors = embedder.embed_passages([c.text for c in chunks])
    dimension = embedder.identity.dimension
    if len(vectors) != len(chunks) or any(len(v) != dimension for v in vectors):
        raise EmbeddingUnavailable(f"embedder returned vectors that are not {dimension}-d")
    return vectors


async def embed_and_store(
    chunks: Sequence[Chunk],
    embedder: Embedder,
    store: VectorStore,
    session: AsyncSession | None = None,
) -> int:
    """
    Embed *chunks* and write them to the vector store and the SQL mirror.

    Binds the model guard first (``EmbeddingModelMismatch`` if the collection holds another
    model's vectors).  Returns the number of chunks written.
    """
    if not chunks:
        return 0
    ident = embedder.identity
    store.bind_model(ident.model, ident.revision, ident.dimension)
    vectors = embed_chunks(chunks, embedder)  # may raise; nothing has been written yet
    store.upsert(list(chunks), vectors)
    if session is not None:
        for chunk in chunks:
            await session.merge(to_sql_row(chunk))
        await session.commit()
    return len(chunks)


# ── Diff-based sync (task 1.4) ────────────────────────────────────────────────


@dataclass(frozen=True)
class SchemeDiff:
    """How one scheme's freshly parsed chunks differ from what is stored."""

    added: tuple[Chunk, ...]
    changed: tuple[Chunk, ...]
    unchanged: tuple[Chunk, ...]
    removed_ids: tuple[str, ...]

    @property
    def to_embed(self) -> tuple[Chunk, ...]:
        return self.added + self.changed

    @property
    def is_unchanged(self) -> bool:
        return not (self.added or self.changed or self.removed_ids)


def diff_chunks(stored_hashes: dict[str, str], chunks: Sequence[Chunk]) -> SchemeDiff:
    """Compare new chunks with ``{chunk_id: content_hash}`` from the store."""
    added, changed, unchanged = [], [], []
    for chunk in chunks:
        old = stored_hashes.get(chunk.chunk_id)
        if old is None:
            added.append(chunk)
        elif old != chunk.content_hash:
            changed.append(chunk)
        else:
            unchanged.append(chunk)
    new_ids = {c.chunk_id for c in chunks}
    removed = sorted(cid for cid in stored_hashes if cid not in new_ids)
    return SchemeDiff(tuple(added), tuple(changed), tuple(unchanged), tuple(removed))


async def sync_scheme(
    scheme_id: str,
    chunks: Sequence[Chunk],
    embedder: Embedder,
    store: VectorStore,
    session: AsyncSession | None = None,
) -> SchemeDiff:
    """
    Bring one source's stored chunks in line with *chunks* (a successful, non-empty parse).

    * unchanged hash  → no embedding call; ``fetched_on`` (and ``as_of``) refreshed, because the
      fetch confirmed the content (arch §6.1);
    * changed / added → embedded and upserted;
    * gone from the page → deleted.

    Every embedding happens before the first write, so an embedding failure leaves the scheme's
    previous chunks exactly as they were (edge-case 1.9).
    """
    if not chunks:
        raise ValueError(
            "sync_scheme needs the parsed chunks; a failed parse must keep the old ones"
        )
    if any(c.scheme_id != scheme_id for c in chunks):
        raise ValueError(f"all chunks must belong to {scheme_id!r}")

    ident = embedder.identity
    store.bind_model(ident.model, ident.revision, ident.dimension)
    diff = diff_chunks(store.get_hashes(scheme_id), chunks)

    vectors = embed_chunks(diff.to_embed, embedder) if diff.to_embed else []  # may raise
    store.upsert(list(diff.to_embed), vectors)
    store.update_metadata(list(diff.unchanged))
    store.delete_ids(list(diff.removed_ids))

    if session is not None:
        for chunk in chunks:
            await session.merge(to_sql_row(chunk))
        if diff.removed_ids:
            await session.execute(
                delete(CorpusChunk).where(CorpusChunk.chunk_id.in_(diff.removed_ids))
            )
        await session.commit()

    log.info(
        "ingestion_unchanged" if diff.is_unchanged else "ingestion_synced",
        category="ingestion",
        scheme_id=scheme_id,
        added=len(diff.added),
        changed=len(diff.changed),
        unchanged=len(diff.unchanged),
        removed=len(diff.removed_ids),
    )
    return diff
