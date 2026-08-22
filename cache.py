import json
import os
import shutil
import sqlite3
import sys
import time


# Back compat for the old project name. The old directory is moved to
# the new one once; nothing is ever deleted.
_LEGACY_ENV = "REEL_WATCHER_CACHE"
_LEGACY_DIRNAME = "reel-watcher"
_DIRNAME = "filmroom"
_DB_NAME = "transcripts.db"

_warned_legacy_env: set[str] = set()
_warned_stale_dir: set[str] = set()


def _log(message: str) -> None:
    print(f"[filmroom] {message}", file=sys.stderr)


def cache_path() -> str:
    """Resolve the transcript database path.

    Order:
    1. FILMROOM_CACHE, when set.
    2. REEL_WATCHER_CACHE, when set, with a one line rename warning.
    3. ~/.cache/filmroom/transcripts.db. When that directory does not
       exist yet but ~/.cache/reel-watcher does, the whole old
       directory moves to the new name first.
    """
    override = os.environ.get("FILMROOM_CACHE")
    if override:
        return override

    legacy = os.environ.get(_LEGACY_ENV)
    if legacy:
        if legacy not in _warned_legacy_env:
            _warned_legacy_env.add(legacy)
            _log(
                f"{_LEGACY_ENV} is renamed to FILMROOM_CACHE; "
                "using its value this run."
            )
        return legacy

    return _default_path_with_migration()


def _default_path_with_migration() -> str:
    new_dir = os.path.join(_cache_root(), _DIRNAME)
    old_dir = os.path.join(_cache_root(), _LEGACY_DIRNAME)

    new_exists = os.path.isdir(new_dir)
    old_exists = os.path.isdir(old_dir)

    if not new_exists and old_exists:
        try:
            os.makedirs(os.path.dirname(new_dir), exist_ok=True)
            shutil.move(old_dir, new_dir)
            _log(f"moved cache directory {old_dir} to {new_dir}")
        except OSError as exc:
            _log(f"could not move {old_dir} to {new_dir}: {exc}")
    elif new_exists and old_exists and old_dir not in _warned_stale_dir:
        _warned_stale_dir.add(old_dir)
        _log(
            f"old cache directory {old_dir} still exists; "
            "delete it by hand if you want."
        )

    return os.path.join(new_dir, _DB_NAME)


def _cache_root() -> str:
    return os.path.expanduser("~/.cache")


# Columns added after the first release. Older databases are migrated
# in get_connection with guarded ALTER TABLE statements.
#
# t10 structured output columns. NULL means "row written before this
# column existed", which tools report honestly (e.g. re-ingest to get
# segment timings); an empty string or [] means "known to be absent".
_NEW_COLUMNS = (
    ("needs_vision", "INTEGER DEFAULT 0"),
    ("like_count", "INTEGER"),
    ("play_count", "INTEGER"),
    ("saved_collection_ids", "TEXT"),
    ("media_type", "INTEGER"),
    ("code", "TEXT"),
    ("translation", "TEXT"),
    ("stats", "TEXT"),
    ("image_urls", "TEXT"),
    ("vision", "TEXT DEFAULT ''"),
    # Whisper timings as JSON [{start, end, text}]. Stored at ingest;
    # never thrown away again.
    ("segments", "TEXT"),
    # Per-slide structured metadata as JSON [{index, alt, ocr}].
    ("slides_json", "TEXT"),
    # Summary produced at ingest by summarize.py. key_points and quotes
    # are JSON lists; confidence is 'high' (claude CLI) or 'low'
    # (extractive fallback). summary_hash is the content hash the
    # summary was generated from, so unchanged posts are never
    # summarized twice.
    ("summary", "TEXT DEFAULT ''"),
    ("key_points", "TEXT"),
    ("quotes", "TEXT"),
    ("confidence", "TEXT DEFAULT ''"),
    ("summary_hash", "TEXT"),
)


def _loads(value):
    """JSON-decode a stored column, or None when unset/corrupt."""
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(transcripts)").fetchall()
    }
    for name, decl in _NEW_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE transcripts ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError:
            pass


def get_connection() -> sqlite3.Connection:
    path = cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transcripts (
            url TEXT PRIMARY KEY,
            id TEXT,
            source TEXT,
            caption TEXT,
            transcript TEXT,
            slides TEXT,
            content TEXT NOT NULL,
            creator TEXT,
            posted_at TEXT,
            view_count INTEGER,
            tags TEXT,
            fetched_at INTEGER NOT NULL,
            ttl_days INTEGER DEFAULT 30
        )
        """
    )
    _migrate(conn)
    conn.commit()
    return conn


def _row_to_post(row: sqlite3.Row) -> dict:
    post = dict(row)
    post["tags"] = json.loads(post["tags"] or "[]")
    post["saved_collection_ids"] = json.loads(
        post.get("saved_collection_ids") or "[]"
    )
    post["image_urls"] = json.loads(post.get("image_urls") or "[]")
    return {
        "id": post["id"],
        "url": post["url"],
        "source": post["source"],
        "caption": post["caption"],
        "transcript": post["transcript"],
        "slides": post["slides"],
        "content": post["content"],
        "creator": post["creator"],
        "posted_at": post["posted_at"],
        "view_count": post["view_count"],
        "tags": post["tags"],
        "fetched_at": post["fetched_at"],
        "needs_vision": bool(post.get("needs_vision") or 0),
        "like_count": post.get("like_count"),
        "play_count": post.get("play_count"),
        "saved_collection_ids": post["saved_collection_ids"],
        "media_type": post.get("media_type"),
        "code": post.get("code"),
        "translation": post.get("translation"),
        "stats": json.loads(post["stats"]) if post.get("stats") else None,
        "image_urls": post["image_urls"],
        # t10 structured output. None = column predates the row.
        "segments": _loads(post.get("segments")),
        "slides_json": _loads(post.get("slides_json")),
        "summary": post.get("summary") or "",
        "key_points": _loads(post.get("key_points")),
        "quotes": _loads(post.get("quotes")),
        "confidence": post.get("confidence") or "",
        "vision": post.get("vision") or "",
    }


def cache_get(url) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM transcripts WHERE url = ?",
            (url,),
        ).fetchone()

    if row is None:
        return None

    if int(time.time()) - row["fetched_at"] > row["ttl_days"] * 86400:
        return None

    return _row_to_post(row)


def cache_set(
    url,
    *,
    content,
    caption="",
    transcript="",
    slides="",
    id="",
    source="",
    creator="",
    posted_at=None,
    view_count=None,
    tags=None,
    needs_vision=0,
    like_count=None,
    play_count=None,
    saved_collection_ids=None,
    media_type=None,
    code="",
    translation=None,
    stats=None,
    image_urls=None,
    segments=None,
    slides_json=None,
    summary=None,
    key_points=None,
    quotes=None,
    confidence=None,
    summary_hash=None,
    ttl_days=30,
) -> None:
    fetched_at = int(time.time())
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO transcripts (
                url, id, source, caption, transcript, slides, content, creator,
                posted_at, view_count, tags, fetched_at, ttl_days,
                needs_vision, like_count, play_count, saved_collection_ids,
                media_type, code, translation, stats, image_urls,
                segments, slides_json, summary, key_points, quotes,
                confidence, summary_hash
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(url) DO UPDATE SET
                id = excluded.id,
                source = excluded.source,
                caption = excluded.caption,
                transcript = excluded.transcript,
                slides = excluded.slides,
                content = excluded.content,
                creator = excluded.creator,
                posted_at = excluded.posted_at,
                view_count = excluded.view_count,
                tags = excluded.tags,
                fetched_at = excluded.fetched_at,
                ttl_days = excluded.ttl_days,
                needs_vision = excluded.needs_vision,
                like_count = excluded.like_count,
                play_count = excluded.play_count,
                saved_collection_ids = excluded.saved_collection_ids,
                media_type = excluded.media_type,
                code = excluded.code,
                translation = excluded.translation,
                stats = excluded.stats,
                image_urls = excluded.image_urls,
                segments = COALESCE(excluded.segments, transcripts.segments),
                slides_json = COALESCE(excluded.slides_json, transcripts.slides_json),
                summary = COALESCE(excluded.summary, transcripts.summary),
                key_points = COALESCE(excluded.key_points, transcripts.key_points),
                quotes = COALESCE(excluded.quotes, transcripts.quotes),
                confidence = COALESCE(excluded.confidence, transcripts.confidence),
                summary_hash = COALESCE(excluded.summary_hash, transcripts.summary_hash)
            """,
            (
                url,
                id,
                source,
                caption,
                transcript,
                slides,
                content,
                creator,
                posted_at,
                view_count,
                json.dumps(tags or []),
                fetched_at,
                ttl_days,
                int(needs_vision),
                like_count,
                play_count,
                json.dumps(saved_collection_ids or []),
                media_type,
                code,
                translation,
                json.dumps(stats) if stats is not None else None,
                json.dumps(image_urls or []),
                # Callers that do not pass structured fields keep the old
                # value on conflict (COALESCE above) instead of wiping it.
                json.dumps(segments) if segments is not None else None,
                json.dumps(slides_json) if slides_json is not None else None,
                summary,
                json.dumps(key_points) if key_points is not None else None,
                json.dumps(quotes) if quotes is not None else None,
                confidence,
                summary_hash,
            ),
        )


def update_summary(
    url: str,
    *,
    summary: str,
    key_points: list,
    quotes: list,
    confidence: str,
    summary_hash: str,
) -> None:
    """Store a generated summary against its content hash.

    Separate from cache_set so refreshing a summary never bumps
    fetched_at (the TTL) or rewrites ingest-owned columns.
    """
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE transcripts SET
                summary = ?,
                key_points = ?,
                quotes = ?,
                confidence = ?,
                summary_hash = ?
            WHERE url = ?
            """,
            (
                summary,
                json.dumps(key_points),
                json.dumps(quotes),
                confidence,
                summary_hash,
                url,
            ),
        )


def cache_get_all() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM transcripts ORDER BY fetched_at DESC"
        ).fetchall()

    return [_row_to_post(row) for row in rows]
