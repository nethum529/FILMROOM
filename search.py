import hashlib
import json
import sqlite3
import struct

import cache
import embeddings

RRF_K = 60
CHUNK_SIZE = 1500
CHUNK_OVERLAP = 150
SNIPPET_CHARS = 300


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into chunks of about `size` chars with `overlap` char overlap."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunks.append(text[start:end])
        if end == len(text):
            break
        start = end - overlap
    return chunks


def trim_snippet(text: str, limit: int = SNIPPET_CHARS) -> str:
    """Collapse whitespace and cut to about `limit` chars on a word boundary."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut + "..."


def _serialize_vector(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _load_sqlite_vec(conn: sqlite3.Connection) -> None:
    try:
        import sqlite_vec

        # CPython's sqlite3 blocks extension loading until it is enabled.
        if hasattr(conn, "enable_load_extension"):
            conn.enable_load_extension(True)
        sqlite_vec.load(conn)
    except Exception:
        pass


def ensure_fts(conn: sqlite3.Connection) -> None:
    _load_sqlite_vec(conn)
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts
        USING fts5(url UNINDEXED, content, content='transcripts')
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS transcripts_fts_ai
        AFTER INSERT ON transcripts BEGIN
            INSERT INTO transcripts_fts(rowid, url, content)
            VALUES (new.rowid, new.url, new.content);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS transcripts_fts_ad
        AFTER DELETE ON transcripts BEGIN
            INSERT INTO transcripts_fts(transcripts_fts, rowid, url, content)
            VALUES ('delete', old.rowid, old.url, old.content);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS transcripts_fts_au
        AFTER UPDATE ON transcripts BEGIN
            INSERT INTO transcripts_fts(transcripts_fts, rowid, url, content)
            VALUES ('delete', old.rowid, old.url, old.content);
            INSERT INTO transcripts_fts(rowid, url, content)
            VALUES (new.rowid, new.url, new.content);
        END
        """
    )
    transcript_count = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
    indexed_count = conn.execute("SELECT COUNT(*) FROM transcripts_fts_docsize").fetchone()[
        0
    ]
    if transcript_count and indexed_count < transcript_count:
        conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES ('rebuild')")
    conn.commit()


def rebuild_fts_index() -> int:
    with cache.get_connection() as conn:
        ensure_fts(conn)
        count = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
        conn.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES ('rebuild')")
        conn.commit()
        return count


def keyword_search(query: str, limit: int = 20) -> list[dict]:
    """FTS5 keyword search. Score is bm25 (lower is better)."""
    if not query.strip():
        return []

    with cache.get_connection() as conn:
        ensure_fts(conn)
        rows = conn.execute(
            """
            SELECT
                f.url,
                snippet(transcripts_fts, 1, '<mark>', '</mark>', '...', 24) AS snippet,
                t.creator,
                t.tags,
                bm25(transcripts_fts) AS score
            FROM transcripts_fts AS f
            JOIN transcripts AS t ON t.rowid = f.rowid
            WHERE transcripts_fts MATCH ?
            ORDER BY score
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()

    return [
        {
            "url": row["url"],
            "snippet": row["snippet"],
            "creator": row["creator"],
            "tags": json.loads(row["tags"] or "[]"),
            "score": float(row["score"]),
        }
        for row in rows
    ]


# Kept for backwards compatibility with older callers.
search_cache = keyword_search


# ---------------------------------------------------------------------------
# Semantic search (sqlite-vec + local embeddings)
# ---------------------------------------------------------------------------

def _ensure_vec_tables(conn: sqlite3.Connection) -> bool:
    """Create the vector tables. Returns False when sqlite-vec is unusable."""
    _load_sqlite_vec(conn)
    try:
        conn.execute(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS transcript_chunks_vec USING vec0(
                embedding float[{embeddings.EMBED_DIM}] distance_metric=cosine
            )
            """
        )
    except Exception:
        return False
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transcript_chunks (
            id INTEGER PRIMARY KEY,
            transcript_rowid INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL,
            chunk_text TEXT NOT NULL,
            UNIQUE(transcript_rowid, chunk_index)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transcripts_vec_state (
            transcript_rowid INTEGER PRIMARY KEY,
            content_hash TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return True


def semantic_ready() -> tuple[bool, str]:
    """(available, reason) for running semantic queries."""
    if embeddings.embed_query is None:  # pragma: no cover - defensive
        return False, "embeddings unavailable"
    with cache.get_connection() as conn:
        if not _ensure_vec_tables(conn):
            return False, "sqlite-vec extension unavailable"
    probe = embeddings.embed_query("readiness probe")
    if probe is None:
        reason = embeddings.last_error() or "embedding model unavailable"
        return False, reason
    return True, ""


def index_embeddings() -> dict:
    """Embed cached rows whose content changed since the last run.

    Returns counts: indexed (rows embedded), skipped (already current),
    and available/reason so callers can report degradation.
    """
    report = {"indexed": 0, "skipped": 0, "chunks": 0, "available": True, "reason": ""}
    with cache.get_connection() as conn:
        if not _ensure_vec_tables(conn):
            report["available"] = False
            report["reason"] = "sqlite-vec extension unavailable"
            return report

        pending = []
        for row in conn.execute("SELECT rowid, content FROM transcripts").fetchall():
            digest = hashlib.sha256(row["content"].encode("utf-8")).hexdigest()
            state = conn.execute(
                "SELECT content_hash FROM transcripts_vec_state WHERE transcript_rowid = ?",
                (row["rowid"],),
            ).fetchone()
            if state and state["content_hash"] == digest:
                report["skipped"] += 1
                continue
            pending.append((row["rowid"], row["content"], digest))

        if not pending:
            return report

        chunk_lists = [chunk_text(content) for _, content, _ in pending]
        flat_texts = [text for chunks in chunk_lists for text in chunks]
        vectors = embeddings.embed_texts(flat_texts)
        if vectors is None:
            report["available"] = False
            report["reason"] = (
                embeddings.last_error() or "embedding model unavailable"
            )
            return report

        cursor_pos = 0
        for (rowid, content, digest), chunks in zip(pending, chunk_lists):
            old = conn.execute(
                "SELECT id FROM transcript_chunks WHERE transcript_rowid = ?",
                (rowid,),
            ).fetchall()
            for stale in old:
                conn.execute("DELETE FROM transcript_chunks WHERE id = ?", (stale["id"],))
                conn.execute(
                    "DELETE FROM transcript_chunks_vec WHERE rowid = ?",
                    (stale["id"],),
                )
            for index, text in enumerate(chunks):
                cursor = conn.execute(
                    """
                    INSERT INTO transcript_chunks (transcript_rowid, chunk_index, chunk_text)
                    VALUES (?, ?, ?)
                    """,
                    (rowid, index, text),
                )
                chunk_id = cursor.lastrowid
                conn.execute(
                    "INSERT INTO transcript_chunks_vec(rowid, embedding) VALUES (?, ?)",
                    (chunk_id, _serialize_vector(vectors[cursor_pos])),
                )
                cursor_pos += 1
                report["chunks"] += 1
            conn.execute(
                """
                INSERT INTO transcripts_vec_state (transcript_rowid, content_hash)
                VALUES (?, ?)
                ON CONFLICT(transcript_rowid) DO UPDATE SET content_hash = excluded.content_hash
                """,
                (rowid, digest),
            )
            report["indexed"] += 1
        conn.commit()
    return report


def reindex_search() -> dict:
    """Rebuild missing FTS and vector entries. Reports per-indexer counts."""
    fts_count = rebuild_fts_index()
    vec_report = index_embeddings()
    return {
        "fts_rows": fts_count,
        "rows_embedded": vec_report["indexed"],
        "rows_skipped": vec_report["skipped"],
        "chunks_embedded": vec_report["chunks"],
        "semantic_available": vec_report["available"],
        "reason": vec_report["reason"],
    }


def semantic_search(query: str, limit: int = 20) -> list[dict]:
    """Nearest chunks by cosine distance. Score is cosine distance (lower=better).

    Returns [] when the semantic stack is unavailable; use semantic_ready()
    to distinguish that from a genuine empty result.
    """
    query_vector = embeddings.embed_query(query)
    if query_vector is None:
        return []

    with cache.get_connection() as conn:
        if not _ensure_vec_tables(conn):
            return []
        candidates = min(limit * 4, 256)
        hits = conn.execute(
            """
            SELECT rowid, distance
            FROM transcript_chunks_vec
            WHERE embedding MATCH ?
              AND k = ?
            ORDER BY distance
            """,
            (_serialize_vector(query_vector), candidates),
        ).fetchall()
        if not hits:
            return []

        # Keep only the best chunk per post.
        best_by_post: dict[int, tuple[float, str]] = {}
        for hit in hits:
            meta = conn.execute(
                "SELECT transcript_rowid, chunk_text FROM transcript_chunks WHERE id = ?",
                (hit["rowid"],),
            ).fetchone()
            if meta is None:
                continue
            trid = meta["transcript_rowid"]
            if trid not in best_by_post or hit["distance"] < best_by_post[trid][0]:
                best_by_post[trid] = (hit["distance"], meta["chunk_text"])

        results = []
        for trid, (distance, chunk) in sorted(
            best_by_post.items(), key=lambda item: item[1][0]
        )[:limit]:
            row = conn.execute(
                "SELECT url, source, creator, tags FROM transcripts WHERE rowid = ?",
                (trid,),
            ).fetchone()
            if row is None:
                continue
            results.append(
                {
                    "url": row["url"],
                    "source": row["source"],
                    "creator": row["creator"],
                    "tags": json.loads(row["tags"] or "[]"),
                    "score": float(distance),
                    "snippet": trim_snippet(chunk),
                }
            )
        return results


def hybrid_search(query: str, limit: int = 20) -> list[dict]:
    """FTS5 + semantic results merged with reciprocal rank fusion.

    Score is an RRF score (higher is better). Snippets come from FTS5's
    snippet() for keyword matches, or from the best-matching chunk trimmed
    to ~300 chars for semantic-only matches. When the semantic stack is
    missing this degrades to keyword_search output.
    """
    if not query.strip():
        return []

    fts_hits = keyword_search(query, limit)

    ready, _reason = semantic_ready()
    sem_hits = semantic_search(query, limit) if ready else []

    fused: dict[str, dict] = {}
    for rank, hit in enumerate(fts_hits, start=1):
        entry = fused.setdefault(hit["url"], {"score": 0.0})
        entry["score"] += 1.0 / (RRF_K + rank)
        entry["snippet"] = hit["snippet"]
        entry["via_fts"] = True
    for rank, hit in enumerate(sem_hits, start=1):
        entry = fused.setdefault(hit["url"], {"score": 0.0})
        entry["score"] += 1.0 / (RRF_K + rank)
        entry.setdefault("snippet", hit["snippet"])
        entry["via_semantic"] = True

    ranked = sorted(fused.items(), key=lambda item: item[1]["score"], reverse=True)[:limit]

    with cache.get_connection() as conn:
        merged = []
        for url, entry in ranked:
            row = conn.execute(
                "SELECT source, creator, tags FROM transcripts WHERE url = ?",
                (url,),
            ).fetchone()
            merged.append(
                {
                    "url": url,
                    "source": row["source"] if row else "",
                    "creator": row["creator"] if row else "",
                    "tags": json.loads(row["tags"]) if row and row["tags"] else [],
                    "score": round(entry["score"], 6),
                    "snippet": entry.get("snippet", ""),
                }
            )
    return merged
