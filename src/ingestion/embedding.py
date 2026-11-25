"""
embedding.py — embed chunks and store them (task 1.3).

Embeddings and metadata go to the vector store; the SQL ``corpus_chunk`` table gets
the same metadata plus a 512-character text preview (arch §6.1, §5.3).

All chunks are embedded *before* anything is written, so a mid-batch embedding
failure leaves previously stored chunks untouched (edge-case 1.9).  Diff-based
re-embedding (only changed chunks) is task 1.4 and sits on top of this.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import CorpusChunk
from src.core.embedder import Embedder, EmbeddingUnavailable
from src.core.vector_store import Chunk, VectorStore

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
