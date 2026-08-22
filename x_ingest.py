"""Ingest X bookmarks and single tweets into the cache.

Same pipeline contract as ingest.py (Instagram): one process_* function
per item, a summary dict per folder run, rows written through cache_set
with source="x".

Per tweet (see x_api_report.md):
- text: note_tweet result text when present, else legacy.full_text,
  with t.co links expanded via entities.urls.
- media: photos OCR'd with the shared tesseract path; videos downloaded
  as the highest-bitrate mp4 and transcribed with the shared Whisper
  helper (VAD first). X has no caption tracks, so silence stores
  "[no speech]" instead of garbage.
- grok translation stored when present, in its own column and inline so
  full-text search can hit it.
"""

import datetime
import itertools
import os
import sys
import tempfile
import time

import requests

import cache
import ingest
import tagging
import x_api


def log(message: str) -> None:
    print(f"[reel-watcher] x_ingest: {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Pure extraction helpers
# ---------------------------------------------------------------------------

def unwrap_retweet(tweet: dict) -> tuple[dict, bool]:
    """Retweets carry the real tweet in legacy.retweeted_status_result."""
    inner = ((tweet.get("legacy") or {}).get("retweeted_status_result")
             or {}).get("result")
    if isinstance(inner, dict) and inner.get("rest_id"):
        return inner, True
    return tweet, False


def tweet_text(tweet: dict) -> str:
    """note_tweet result text when present, else legacy.full_text."""
    note = ((tweet.get("note_tweet") or {}).get("note_tweet_results")
            or {}).get("result") or {}
    if note.get("text"):
        return note["text"]
    return (tweet.get("legacy") or {}).get("full_text") or ""


def entities_urls(tweet: dict) -> list[dict]:
    """Link and media entities from both the short and the long body."""
    legacy = tweet.get("legacy") or {}
    entities = legacy.get("entities") or {}
    urls = list(entities.get("urls") or [])
    urls.extend(entities.get("media") or [])
    note = ((tweet.get("note_tweet") or {}).get("note_tweet_results")
            or {}).get("result") or {}
    urls.extend((note.get("entity_set") or {}).get("urls") or [])
    return urls


def expand_links(text: str, url_entities: list[dict]) -> str:
    """Replace t.co links with their expanded targets.

    Plain replacement on purpose: Twitter's indices are UTF-16 code
    units, which drift out of sync with Python string offsets as soon as
    emoji or astral characters appear.
    """
    for entity in url_entities:
        short = entity.get("url") or ""
        expanded = entity.get("expanded_url") or ""
        if short and expanded:
            text = text.replace(short, expanded)
    return text


def author(tweet: dict) -> tuple[str, str]:
    """(screen_name, display name) of the tweet author."""
    result = (((tweet.get("core") or {}).get("user_results") or {})
              .get("result") or {})
    core = result.get("core") or {}
    return core.get("screen_name") or "", core.get("name") or ""


def parse_created_at(value: str) -> str | None:
    """'Wed Aug 19 08:23:00 +0000 2026' -> '2026-08-19'."""
    if not value:
        return None
    parsed = datetime.datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y")
    return parsed.strftime("%Y-%m-%d")


def quoted_line(tweet: dict) -> str:
    """Quoted tweet as '@screen_name: text', one level deep."""
    inner = (tweet.get("quoted_status_result") or {}).get("result")
    if not isinstance(inner, dict):
        return ""
    handle, _name = author(inner)
    text = tweet_text(inner)
    if not text:
        return ""
    prefix = f"@{handle}: " if handle else ""
    return prefix + text


def grok_translation(tweet: dict) -> str:
    """Free Grok translation text when available, else empty."""
    info = tweet.get("grok_translated_post_with_availability") or {}
    if not info.get("is_available"):
        return ""
    return ((info.get("data") or {}).get("translation") or "").strip()


def tweet_stats(legacy: dict) -> dict:
    """favorite/retweet/reply/quote/bookmark counts as plain ints."""
    stats = {}
    for key in ("favorite_count", "retweet_count", "reply_count",
                "quote_count", "bookmark_count"):
        try:
            stats[key[: -len("_count")]] = int(legacy.get(key) or 0)
        except (TypeError, ValueError):
            stats[key[: -len("_count")]] = 0
    return stats


def view_count_int(tweet: dict) -> int | None:
    count = (tweet.get("views") or {}).get("count")
    try:
        return int(count)
    except (TypeError, ValueError):
        return None


def media_items(tweet: dict) -> list[dict]:
    legacy = tweet.get("legacy") or {}
    return (legacy.get("extended_entities") or {}).get("media") or []


def best_video_url(media: dict) -> str:
    """Highest bitrate progressive mp4 variant; HLS is ignored."""
    variants = (media.get("video_info") or {}).get("variants") or []
    mp4s = [v for v in variants
            if v.get("content_type") == "video/mp4" and v.get("url")]
    if not mp4s:
        return ""
    return max(mp4s, key=lambda v: v.get("bitrate") or 0)["url"]


def photo_large_url(media: dict) -> str:
    """Photo URL at name=large, keeping the real format extension."""
    url = media.get("media_url_https") or ""
    filename = url.rsplit("/", 1)[-1]
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    if ext not in ("png", "jpg", "jpeg", "webp"):
        ext = "jpg"
    return f"{url}?format={ext}&name=large"


def collect_image_urls(tweet: dict) -> list[str]:
    """Image URLs for the vision pass: photos plus video poster frames."""
    urls: list[str] = []
    for media in media_items(tweet):
        if media.get("type") == "photo":
            url = photo_large_url(media)
        else:
            url = media.get("media_url_https") or ""
        if url:
            urls.append(url)
    return urls


# ---------------------------------------------------------------------------
# Media downloads and transcription
# ---------------------------------------------------------------------------

def download_media(url: str, dest: str) -> None:
    """Plain GET of an unsigned twimg URL. No cookies, no headers needed."""
    with requests.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with open(dest, "wb") as handle:
            for chunk in response.iter_content(chunk_size=1 << 16):
                if chunk:
                    handle.write(chunk)


def transcribe_video(media: dict, tmpdir: str) -> tuple[str, int, list]:
    """Download the mp4, extract audio, Whisper it.

    Returns (text, needs_vision, segments). X has no subtitle tracks, so
    the ladder is a single Whisper pass with VAD. No speech detected
    means "[no speech]" and a vision flag so the vision pass can look
    for on-screen text.
    """
    url = best_video_url(media)
    if not url:
        raise RuntimeError("video media has no mp4 variant")
    video_path = os.path.join(tmpdir, "video.mp4")
    download_media(url, video_path)

    audio_path = ingest.extract_audio(video_path, tmpdir) or video_path
    result = ingest.transcribe_audio(audio_path)
    if not result.text.strip():
        return "[no speech]", 1, []
    return result.text, 0, result.segments


# ---------------------------------------------------------------------------
# Per-tweet pipeline
# ---------------------------------------------------------------------------

def status_url(handle: str, rest_id: str) -> str:
    return f"https://x.com/{handle}/status/{rest_id}"


def build_content(text: str, quoted: str, translation: str, stats: dict,
                  views: int | None, transcript: str, images: list[str]) -> str:
    parts: list[str] = [f"[Tweet]\n{text}" if text else "[Tweet]"]
    if quoted:
        parts.append(f"[Quoted]\n{quoted}")
    if translation:
        parts.append(f"[Translation]\n{translation}")
    stat_bits = [f"likes {stats.get('favorite', 0)}",
                 f"reposts {stats.get('retweet', 0)}",
                 f"replies {stats.get('reply', 0)}",
                 f"quotes {stats.get('quote', 0)}",
                 f"bookmarks {stats.get('bookmark', 0)}"]
    if views is not None:
        stat_bits.append(f"views {views}")
    parts.append("[Stats] " + ", ".join(stat_bits))
    if transcript:
        parts.append(f"[Transcript]\n{transcript}")
    image_blocks = "\n\n".join(
        f"[Image {index}]\n{text_}"
        for index, text_ in enumerate(images, start=1) if text_
    )
    if image_blocks:
        parts.append(f"[Images]\n{image_blocks}")
    return "\n\n".join(parts)


def process_tweet(tweet: dict, force: bool = False) -> dict:
    """One tweet through the pipeline. Returns a status record."""
    rest_id = str(tweet.get("rest_id") or "")
    handle, _display = author(tweet)
    url = status_url(handle, rest_id)

    cached = cache.cache_get(url)
    if cached and not force:
        return {"status": "skipped", "url": url, "id": rest_id}

    content_tweet, is_repost = unwrap_retweet(tweet)

    text = expand_links(tweet_text(content_tweet),
                        entities_urls(content_tweet))
    if is_repost:
        inner_handle, _name = author(content_tweet)
        text = f"[Repost of @{inner_handle}]\n{text}"

    created_at = (content_tweet.get("legacy") or {}).get("created_at") or ""
    posted_at = parse_created_at(created_at)
    stats = tweet_stats(content_tweet.get("legacy") or {})
    views = view_count_int(content_tweet)
    quoted = quoted_line(content_tweet)
    translation = grok_translation(content_tweet)
    image_urls = collect_image_urls(content_tweet)

    transcript = ""
    needs_vision = 0
    ocr_texts: list[str] = []
    segments: list = []

    with tempfile.TemporaryDirectory(prefix="reel-watcher-x-") as tmpdir:
        for index, media in enumerate(media_items(content_tweet)):
            media_type = media.get("type")
            if media_type == "video":
                try:
                    transcript, needs_vision, segments = transcribe_video(
                        media, tmpdir
                    )
                except Exception as exc:
                    # No transcript, but the poster frame may still hold
                    # text worth describing in the vision pass.
                    log(f"transcription failed for {rest_id}: {exc}")
                    needs_vision = 1
            elif media_type == "photo":
                try:
                    ocr_texts.append(ingest.ocr_image(photo_large_url(media)))
                except Exception as exc:
                    log(f"OCR failed on image {index} of {rest_id}: {exc}")

    content = build_content(text, quoted, translation, stats, views,
                            transcript, ocr_texts)
    tags = tagging.auto_tag(content)
    cache.cache_set(
        url,
        id=rest_id,
        source="x",
        caption=text,
        transcript=transcript,
        slides="\n\n".join(t for t in ocr_texts if t),
        content=content,
        creator=handle,
        posted_at=posted_at,
        view_count=views,
        tags=tags,
        needs_vision=needs_vision,
        like_count=stats.get("favorite"),
        translation=translation or None,
        stats=stats or None,
        image_urls=image_urls,
        code="",
        segments=segments or None,
        slides_json=[
            {"index": i, "alt": "", "ocr": t}
            for i, t in enumerate(ocr_texts, start=1) if t
        ] or None,
    )

    # Same contract as ingest.py: summary at ingest, never fatal.
    try:
        import summarize

        summarize.summarize_cached_post(url)
    except Exception as exc:
        log(f"summary generation failed for {rest_id}: {exc}")
    return {"status": "new", "url": url, "id": rest_id}


def process_single_url(url: str, force: bool = False) -> dict:
    """A pasted x.com/<user>/status/<id> URL."""
    rest_id = x_api.extract_tweet_id(url)
    tweet = x_api.tweet_by_id(rest_id)
    return process_tweet(tweet, force=force)


# ---------------------------------------------------------------------------
# Folder ingestion
# ---------------------------------------------------------------------------

def resolve_folder(ref: str) -> tuple[str | None, str]:
    """Folder id for a name/id ref, or None for all bookmarks.

    Returns (folder_id_or_None, note). When the account cannot use
    bookmark collections at all (X returns AuthorizationError 37), any
    folder request falls back to all bookmarks with a clear note instead
    of failing.
    """
    ref = str(ref).strip()
    if not ref:
        return None, ""

    try:
        folders = x_api.list_bookmark_folders()
    except RuntimeError as exc:
        if "not authorized" in str(exc).lower():
            note = (
                "bookmark folders are not available for this account; "
                "indexed all bookmarks instead"
            )
            log(note)
            return None, note
        raise

    lowered = ref.lower()
    exact = [f for f in folders if f["name"].lower() == lowered]
    partial = [f for f in folders if lowered in f["name"].lower()]
    by_id = [f for f in folders if f["id"] == ref]
    match = by_id[0] if by_id else (exact[0] if exact else (
        partial[0] if partial else None))
    if match is None:
        names = ", ".join(f["name"] for f in folders)
        raise RuntimeError(f"No bookmark folder matching {ref!r}. Folders: {names}")
    return match["id"], ""


def ingest_bookmarks(
    folder: str = "",
    force: bool = False,
    limit: int | None = None,
) -> dict:
    """Ingest all bookmarks or one named folder into the cache.

    Sequential like ingest_collection. Summary mirrors the Instagram
    shape: total, new, skipped, failed, seconds, plus a note when a
    folder request fell back to all bookmarks.
    """
    folder_id, note = resolve_folder(folder)
    target = folder_id or "all"
    log(f"ingesting bookmarks ({target})")

    summary = {
        "folder": target,
        "total": 0, "new": 0, "skipped": 0, "failed": 0,
        "seconds": 0.0,
    }
    if note:
        summary["note"] = note
    started = time.time()

    tweets = x_api.bookmarks(folder_id=folder_id)
    if limit:  # falsy for None, 0, negatives: no cap
        tweets = itertools.islice(tweets, limit)

    for tweet in tweets:
        summary["total"] += 1
        rest_id = str(tweet.get("rest_id"))
        try:
            record = process_tweet(tweet, force=force)
        except Exception as exc:
            summary["failed"] += 1
            log(f"FAILED {rest_id}: {exc}")
            continue
        summary[record["status"]] += 1
        log(f"{summary['total']}: {record['status']} {record['id']} "
            f"({record['url']})")

    summary["seconds"] = round(time.time() - started, 1)
    log(f"done: {summary['total']} tweets, {summary['new']} new, "
        f"{summary['skipped']} skipped, {summary['failed']} failed "
        f"in {summary['seconds']}s")
    return summary
