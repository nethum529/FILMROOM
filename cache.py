import json
import os
import sqlite3
import time


def cache_path() -> str:
    return os.environ.get(
        "REEL_WATCHER_CACHE",
        os.path.expanduser("~/.cache/reel-watcher/transcripts.db"),
    )


# Columns added after the first release. Older databases are migrated
# in get_connection with guarded ALTER TABLE statements.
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
)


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
                media_type, code, translation, stats, image_urls
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                image_urls = excluded.image_urls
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
            ),
        )


def cache_get_all() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM transcripts ORDER BY fetched_at DESC"
        ).fetchall()

    return [_row_to_post(row) for row in rows]
