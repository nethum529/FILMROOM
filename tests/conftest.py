"""Test setup for reel-watcher."""

import hashlib
import math
import os

import pytest

# server.py may re-exec itself at import to set LD_LIBRARY_PATH for CUDA.
# That replay uses the caller's sys.argv, which makes no sense when the
# importer is the pytest runner, and kills the run. Tests never need the
# CUDA compat path, so preset the restart guard to skip the re-exec.
os.environ.setdefault("__REEL_WATCHER_RESTARTED", "1")

# Ingest now generates summaries via the local claude CLI at ingest.
# Tests must never shell out to it: force the extractive path suite-wide.
os.environ.setdefault("FILMROOM_SUMMARY_CLI", "0")


@pytest.fixture
def fake_embeddings(monkeypatch):
    """Inject a deterministic 384-dim bag-of-words embedder.

    Keeps tests free of any real model download while still exercising the
    full sqlite-vec indexing and KNN pipeline.
    """
    import embeddings

    dim = embeddings.EMBED_DIM

    def fake_embed_texts(texts):
        vectors = []
        for text in texts:
            vec = [0.0] * dim
            for word in text.lower().split():
                digest = hashlib.sha256(word.encode("utf-8")).digest()
                index = int.from_bytes(digest[:4], "big") % dim
                vec[index] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
        return vectors

    monkeypatch.setattr(embeddings, "embed_texts", fake_embed_texts)
    monkeypatch.setattr(
        embeddings, "embed_query", lambda query: fake_embed_texts([query])[0]
    )
    return embeddings
