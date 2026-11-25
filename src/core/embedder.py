"""
embedder.py — local BGE embeddings (arch ADR-11, §6.1).

One module owns both embedding paths so the BGE instruction can't be applied to
the wrong side:

* ``embed_passages`` — corpus chunks, embedded exactly as written.
* ``embed_query``    — search queries, prefixed with BGE's retrieval instruction.

Vectors are L2-normalised.  There is no fallback model: if the model cannot be
loaded the embedder raises ``EmbeddingUnavailable`` (ingestion fails loudly, the
Facts Agent reports ``unavailable``).  Mixing models would mix vector spaces.

Usage
-----
    embedder = get_embedder()
    vectors = embedder.embed_passages([c.text for c in chunks])
    q = embedder.embed_query("what is the exit load?")
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)

#: BGE's retrieval instruction.  Applied to queries only (arch §6.1).
QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "

_BATCH_SIZE = 16


class EmbeddingUnavailable(RuntimeError):  # noqa: N818
    """The embedding model could not be loaded or run."""


@dataclass(frozen=True)
class ModelIdentity:
    """What the model guard records in the collection metadata and compares on start-up."""

    model: str
    revision: str
    dimension: int


class Embedder(Protocol):
    @property
    def identity(self) -> ModelIdentity: ...

    def embed_passages(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def l2_normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm == 0.0:
        raise EmbeddingUnavailable("embedder produced a zero vector")
    return [x / norm for x in vector]


# ── Real model ────────────────────────────────────────────────────────────────


class FastEmbedEmbedder:
    """``BAAI/bge-base-en-v1.5`` through FastEmbed (ONNX Runtime, CPU, no PyTorch)."""

    def __init__(
        self,
        model: str | None = None,
        revision: str | None = None,
        dimension: int | None = None,
        cache_dir: str | None = None,
        local_files_only: bool | None = None,
    ) -> None:
        self._model_name = model or settings.embedding_model
        self._revision = revision or settings.embedding_model_revision
        self._dimension = dimension or settings.embedding_dimensions
        self._cache_dir = cache_dir or settings.embedding_cache_dir
        self._local_only = (
            settings.embedding_local_files_only if local_files_only is None else local_files_only
        )
        self._model = None

    @property
    def identity(self) -> ModelIdentity:
        return ModelIdentity(self._model_name, self._revision, self._dimension)

    def _load(self):
        if self._model is not None:
            return self._model
        try:
            from fastembed import TextEmbedding

            model = TextEmbedding(
                self._model_name,
                cache_dir=self._cache_dir,
                local_files_only=self._local_only,
            )
        except Exception as exc:  # noqa: BLE001 - any load failure means "no embeddings"
            log.error("embedding_model_load_failed", model=self._model_name, error=str(exc))
            raise EmbeddingUnavailable(f"cannot load {self._model_name}: {exc}") from exc

        # The cache snapshot directory is named after the commit that was loaded.
        actual = Path(model.model._model_dir).name
        if actual != self._revision:
            raise EmbeddingUnavailable(
                f"model revision {actual!r} does not match the pinned {self._revision!r}; "
                "update EMBEDDING_MODEL_REVISION and re-embed the corpus deliberately"
            )
        size = model.get_embedding_size(self._model_name)
        if size != self._dimension:
            raise EmbeddingUnavailable(
                f"model produces {size} dimensions, EMBEDDING_DIMENSIONS is {self._dimension}"
            )
        log.info("embedding_model_loaded", model=self._model_name, revision=actual)
        self._model = model
        return model

    def _embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._load()
        try:
            raw = list(model.embed(texts, batch_size=_BATCH_SIZE))
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingUnavailable(f"embedding failed: {exc}") from exc
        return [l2_normalise([float(x) for x in v]) for v in raw]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embed([QUERY_INSTRUCTION + text])[0]


# ── Deterministic fake (tests) ────────────────────────────────────────────────

_WORD = re.compile(r"[a-z0-9]+")


class FakeEmbedder:
    """
    Deterministic bag-of-words embedder for tests: texts sharing words land close
    together, with no model or network.  The query instruction is embedded like
    any other text, so a test can tell whether it was (wrongly) applied.
    """

    def __init__(self, dimension: int | None = None) -> None:
        self._dimension = dimension or settings.embedding_dimensions
        self.passage_calls: list[list[str]] = []
        self.query_calls: list[str] = []

    @property
    def identity(self) -> ModelIdentity:
        return ModelIdentity("fake-embedder", "test", self._dimension)

    def _vector(self, text: str) -> list[float]:
        vec = [0.0] * self._dimension
        words = _WORD.findall(text.lower()) or ["_empty_"]
        for word in words:
            slot = int(hashlib.sha256(word.encode()).hexdigest(), 16) % self._dimension
            vec[slot] += 1.0
        return l2_normalise(vec)

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        self.passage_calls.append(list(texts))
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.query_calls.append(text)
        return self._vector(QUERY_INSTRUCTION + text)


_embedder: Embedder | None = None


def get_embedder() -> Embedder:
    """Process-wide embedder (lazy; the model loads on first use)."""
    global _embedder
    if _embedder is None:
        _embedder = FastEmbedEmbedder()
    return _embedder


def set_embedder(embedder: Embedder | None) -> None:
    """Swap the process-wide embedder (tests); ``None`` resets to the real model."""
    global _embedder
    _embedder = embedder
