"""Local text embeddings for semantic search.

Model: BAAI/bge-small-en-v1.5 (384 dims, small and fast). The model is
lazy-loaded on first use so importing this module stays cheap. The
sentence-transformers package is an optional dependency: when it is missing
(or the model fails to load) the embed functions return None and callers
fall back to keyword-only search.
"""

import threading

MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384

# bge embedding models expect this prefix on search queries but not on
# passages (see the bge-small-en-v1.5 model card).
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

_model = None
_load_attempted = False
_last_error: str | None = None
_lock = threading.Lock()


def _load_model():
    """Load the model once. Returns None when it cannot be loaded."""
    global _model, _load_attempted, _last_error
    if _load_attempted:
        return _model
    with _lock:
        if _load_attempted:
            return _model
        try:
            from sentence_transformers import SentenceTransformer

            _model = SentenceTransformer(MODEL_NAME)
        except Exception as exc:  # missing package, no network, bad install
            _model = None
            _last_error = f"{type(exc).__name__}: {exc}"
        _load_attempted = True
        return _model


def reset_model() -> None:
    """Forget the loaded model so tests can force a fresh load attempt."""
    global _model, _load_attempted, _last_error
    with _lock:
        _model = None
        _load_attempted = False
        _last_error = None


def last_error() -> str | None:
    """Reason the model is unusable, or None when it loaded fine."""
    return _last_error


def is_available() -> bool:
    """True when sentence-transformers imports and the model loads."""
    return _load_model() is not None


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """Embed passages. Returns None when the semantic stack is unavailable."""
    model = _load_model()
    if model is None:
        return None
    vectors = model.encode(texts, normalize_embeddings=True)
    return [v.tolist() for v in vectors]


def embed_query(query: str) -> list[float] | None:
    """Embed a search query. Returns None when the stack is unavailable."""
    model = _load_model()
    if model is None:
        return None
    vector = model.encode([QUERY_PREFIX + query], normalize_embeddings=True)[0]
    return vector.tolist()
