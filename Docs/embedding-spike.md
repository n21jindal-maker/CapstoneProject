# Embedding spike (task 1.3)

Run 2026-11-24 on the project machine (Windows 11, Python 3.12 venv, CPU only), FastEmbed 0.9.1 with ONNX Runtime 1.32.

| Question | Result |
|---|---|
| Does it load under Smart App Control? | Yes. ONNX Runtime and FastEmbed's dependencies load without a block (SQLAlchemy's compiled extension is the only blocked library, already worked around in `tests/conftest.py`). |
| What does FastEmbed download for `BAAI/bge-base-en-v1.5`? | The **quantised ONNX build** `Qdrant/bge-base-en-v1.5-onnx-Q`, **209 MB** on disk (the architecture estimated about 440 MB for the full-precision model). |
| Output | 768 dimensions, already unit length (norm 0.99999994). The embedder normalises again so the guarantee does not depend on the library. |
| Cold start | 63 s, of which about 45 s was the one-off download. |
| Warm start (files cached) | 1.5 s. |
| Memory | About 500 MB RSS after load, about 700 MB after embedding a batch. A 512 MB host is too small; use at least 1 GB. |
| Batch speed | 47 chunks of about 440 characters in 11.8 s (about 4 chunks/s, batch size 16). A full ingestion of the 47-chunk registry is therefore well under a minute once warm. |
| Revision pin | FastEmbed has no `revision` argument. The cache snapshot directory is named after the commit that was loaded (`199291fdd1aa89faf9c20b722dc72ad5e17aa0d0`), and the embedder compares it with `EMBEDDING_MODEL_REVISION`. A mismatch raises `EmbeddingUnavailable`; it never falls back to another model. |
| Windows caveat | No symlink support without Developer Mode: the Hugging Face cache works but is larger. Harmless. |

## Consequences

- Deploy host: at least 1 GB RAM (update arch §11.4's "roughly 440 MB" to about 210 MB on disk, about 700 MB in memory).
- Set `EMBEDDING_LOCAL_FILES_ONLY=true` on the deployed host once the model is in `EMBEDDING_CACHE_DIR`, so a request never triggers a download.
- Model files live in `.model_cache/` (git-ignored). Running `python scripts/llm_smoke.py` or any ingestion run fetches them.
