import os
import sys

# LD_LIBRARY_PATH must be present when the process starts — os.environ changes
# after startup don't affect the dynamic linker's search path cache.
# If the CUDA 13-only compat dir exists and we haven't restarted yet, re-exec
# ourselves with the correct env so ctranslate2 can find libcublas.so.12.
#
# To set up the compat dir on a CUDA 13-only system:
#   mkdir -p ~/.local/lib/cuda-compat
#   ln -sf /opt/cuda/lib64/libcublas.so.13   ~/.local/lib/cuda-compat/libcublas.so.12
#   ln -sf /opt/cuda/lib64/libcublasLt.so.13 ~/.local/lib/cuda-compat/libcublasLt.so.12
#   ln -sf /opt/cuda/lib64/libcudart.so.13   ~/.local/lib/cuda-compat/libcudart.so.12
_CUDA_COMPAT = os.path.expanduser("~/.local/lib/cuda-compat")
if os.path.isdir(_CUDA_COMPAT) and "__REEL_WATCHER_RESTARTED" not in os.environ:
    _env = {
        **os.environ,
        "LD_LIBRARY_PATH": _CUDA_COMPAT + ":" + os.environ.get("LD_LIBRARY_PATH", ""),
        "__REEL_WATCHER_RESTARTED": "1",
    }
    os.execve(sys.executable, [sys.executable] + sys.argv, _env)

import glob
import io
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import ctranslate2
import requests as _requests
from mcp.server.fastmcp import FastMCP

import cache
import search
import tagging
import wiki_export

mcp = FastMCP("reel-watcher")

_DEVICE = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
_COMPUTE_TYPE = "float16" if _DEVICE == "cuda" else "int8"
_WHISPER_MODEL = "small" if _DEVICE == "cuda" else "base"
_MAX_BATCH_WORKERS = 4
_WHISPER_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Browser / cookie helpers
# ---------------------------------------------------------------------------

def _detect_browser() -> str | None:
    candidates = {
        "chrome": ["google-chrome", "google-chrome-stable", "chrome"],
        "chromium": ["chromium", "chromium-browser"],
        "firefox": ["firefox", "firefox-esr"],
        "edge": ["microsoft-edge", "msedge"],
    }
    for browser, bins in candidates.items():
        if any(shutil.which(b) for b in bins):
            return browser
    return None


_BROWSER = _detect_browser()


def _ytdlp(*args: str) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp"]
    if _BROWSER:
        cmd += ["--cookies-from-browser", _BROWSER]
    return cmd + list(args)


def _find_firefox_cookies() -> str:
    """Return path to the Firefox cookies.sqlite, searching common locations."""
    patterns = [
        "~/.config/mozilla/firefox/*/cookies.sqlite",   # Linux
        "~/.mozilla/firefox/*/cookies.sqlite",           # Linux (alt)
        "~/Library/Application Support/Firefox/Profiles/*/cookies.sqlite",  # macOS
    ]
    for pattern in patterns:
        matches = glob.glob(os.path.expanduser(pattern))
        if matches:
            return matches[0]
    raise RuntimeError(
        "Could not find Firefox cookie file. "
        "Make sure Firefox is installed and you have logged into Instagram in it."
    )


def _instagram_cookies() -> list[dict]:
    """Load Instagram cookies from the user's Firefox profile."""
    import browser_cookie3
    cookie_file = _find_firefox_cookies()
    raw = list(browser_cookie3.firefox(cookie_file=cookie_file, domain_name="instagram.com"))
    return [
        {"name": c.name, "value": c.value, "domain": ".instagram.com", "path": "/"}
        for c in raw
    ]


# ---------------------------------------------------------------------------
# SRT cleaning
# ---------------------------------------------------------------------------

def _clean_srt(content: str) -> str:
    text_lines = []
    skip_timestamp = False
    for line in content.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.isdigit():
            skip_timestamp = True
            continue
        if skip_timestamp and "-->" in line:
            skip_timestamp = False
            continue
        text_lines.append(line)

    # YouTube rolling captions repeat phrases across overlapping blocks —
    # skip any word sequence already present at the tail of our result.
    words = " ".join(text_lines).split()
    result: list[str] = []
    i = 0
    while i < len(words):
        if result:
            skipped = False
            for overlap in range(min(20, len(result), len(words) - i), 1, -1):
                if result[-overlap:] == words[i:i + overlap]:
                    i += overlap
                    skipped = True
                    break
            if not skipped:
                result.append(words[i])
                i += 1
        else:
            result.append(words[i])
            i += 1
    return " ".join(result)


# ---------------------------------------------------------------------------
# Caption
# ---------------------------------------------------------------------------

def _get_caption(url: str) -> str:
    result = subprocess.run(
        _ytdlp("--print", "description", url),
        capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


# ---------------------------------------------------------------------------
# Video transcript
# ---------------------------------------------------------------------------

def _get_video_transcript(url: str, lang: str, tmp: str) -> tuple[str, bool]:
    """Returns (transcript, is_image_carousel).
    is_image_carousel=True means yt-dlp found no video — caller should try OCR."""
    out_template = os.path.join(tmp, "%(id)s.%(ext)s")

    subprocess.run(
        _ytdlp(
            "--write-auto-sub", "--sub-lang", lang,
            "--skip-download", "--convert-subs", "srt",
            "--output", out_template, url,
        ),
        capture_output=True, text=True,
    )

    srt_files = glob.glob(os.path.join(tmp, "*.srt"))
    if srt_files:
        return _clean_srt(open(srt_files[0]).read()), False

    audio_template = os.path.join(tmp, "audio.%(ext)s")
    result = subprocess.run(
        _ytdlp("-x", "--audio-format", "mp3", "--output", audio_template, url),
        capture_output=True, text=True,
    )

    if result.returncode != 0:
        return "", "No video formats found" in result.stderr

    audio_files = glob.glob(os.path.join(tmp, "audio.*"))
    if not audio_files:
        return "", False

    with _WHISPER_LOCK:
        from faster_whisper import WhisperModel
        model = WhisperModel(_WHISPER_MODEL, device=_DEVICE, compute_type=_COMPUTE_TYPE)
        segments, _ = model.transcribe(audio_files[0], language=lang)
    return " ".join(s.text.strip() for s in segments), False


# ---------------------------------------------------------------------------
# Carousel image OCR
# ---------------------------------------------------------------------------

def _get_carousel_image_urls(url: str) -> list[str]:
    from scrapling.fetchers import DynamicFetcher
    cookies = _instagram_cookies()
    page = DynamicFetcher.fetch(url, headless=True, network_idle=True, cookies=cookies, timeout=20000)
    imgs = page.css('img[src*="t51.82787-15"]::attr(src)').getall()
    return list(dict.fromkeys(imgs))


def _preprocess_for_ocr(img):
    from PIL import ImageFilter, ImageOps
    img = img.convert("L")
    img = ImageOps.autocontrast(img)
    img = img.filter(ImageFilter.SHARPEN)
    return img


def _ocr_images(image_urls: list[str]) -> str:
    import pytesseract
    from PIL import Image

    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}
    texts: list[str] = []
    for img_url in image_urls:
        try:
            resp = _requests.get(img_url, headers=headers, timeout=10)
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            text = pytesseract.image_to_string(_preprocess_for_ocr(img), config="--psm 6").strip()
            if text:
                texts.append(text)
        except Exception:
            continue
    return "\n\n---\n\n".join(texts)


# ---------------------------------------------------------------------------
# Instagram saved collection listing
# ---------------------------------------------------------------------------

def _list_instagram_collection(url: str) -> list[str]:
    from scrapling.fetchers import DynamicFetcher
    cookies = _instagram_cookies()
    page = DynamicFetcher.fetch(url, headless=True, network_idle=True, cookies=cookies, timeout=20000)
    links = page.css('a[href*="/p/"]::attr(href)').getall()
    links += page.css('a[href*="/reel/"]::attr(href)').getall()
    seen: set[str] = set()
    result: list[str] = []
    for link in links:
        full = "https://www.instagram.com" + link if link.startswith("/") else link
        if full not in seen:
            seen.add(full)
            result.append(full)
    return result


def _list_videos_from_page(url: str) -> list[str]:
    if "instagram.com" in url and "/saved/" in url:
        return _list_instagram_collection(url)
    result = subprocess.run(
        _ytdlp("--flat-playlist", "--print", "webpage_url", url),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Failed to list videos: {result.stderr[:400]}")
    return [u.strip() for u in result.stdout.strip().splitlines() if u.strip()]


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

def _source_from_url(url: str) -> str:
    if "instagram.com" in url:
        return "instagram"
    if "tiktok.com" in url:
        return "tiktok"
    if "youtube.com" in url or "youtu.be" in url:
        return "youtube"
    return ""


_VALID_MODES = {"full", "summary", "caption"}
_VALID_FIELDS = {
    "url",
    "content",
    "caption",
    "transcript",
    "slides",
    "creator",
    "posted",
    "views",
    "likes",
    "tags",
}
_FULL_TEXT_FIELDS = {"content", "transcript", "slides"}


def _validate_mode(mode: str) -> str:
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {sorted(_VALID_MODES)}")
    return mode


def _normalize_fields(fields: list[str] | tuple[str, ...] | None) -> list[str]:
    if fields is None:
        return ["url", "content"]
    if isinstance(fields, str):
        fields = [field.strip() for field in fields.split(",") if field.strip()]
    normalized = list(fields)
    if not normalized:
        raise ValueError("fields must include at least one field")
    unknown = [field for field in normalized if field not in _VALID_FIELDS]
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(unknown)}")
    return normalized


def _cache_age_days(post: dict | None) -> int | None:
    if not post or not post.get("fetched_at"):
        return None
    return max(0, int((time.time() - post["fetched_at"]) // 86400))


def _extract_summary(content: str, sentences: int = 3) -> str:
    text = (
        content.replace("[Caption]\n", "")
        .replace("[Transcript]\n", "")
        .replace("[Slides]\n", "")
    )
    split = re.split(r"(?<=[.!?])\s+", text.strip())
    summary = " ".join(sentence.strip() for sentence in split[:sentences] if sentence.strip())
    return summary or text.strip()


def _content_for_mode(post: dict, mode: str) -> str:
    _validate_mode(mode)
    if mode == "caption":
        return post.get("caption") or ""
    content = post.get("content") or ""
    if mode == "summary":
        return _extract_summary(content)
    return content


def _post_from_parts(
    url: str,
    *,
    content: str,
    caption: str = "",
    transcript: str = "",
    slides: str = "",
    tags: list[str] | None = None,
) -> dict:
    return {
        "id": "",
        "url": url,
        "source": _source_from_url(url),
        "caption": caption,
        "transcript": transcript,
        "slides": slides,
        "content": content,
        "creator": "",
        "posted_at": None,
        "view_count": None,
        "tags": tags or [],
        "fetched_at": int(time.time()),
    }


def _fetch_transcript_post(url: str, lang: str) -> dict:
    parts: list[str] = []

    caption = _get_caption(url)
    if caption:
        parts.append(f"[Caption]\n{caption}")

    ocr_text = ""
    transcript = ""
    with tempfile.TemporaryDirectory() as tmp:
        transcript, is_carousel = _get_video_transcript(url, lang, tmp)

    if transcript and transcript.strip() != "[no speech detected]":
        parts.append(f"[Transcript]\n{transcript}")
    elif is_carousel:
        image_urls = _get_carousel_image_urls(url)
        if image_urls:
            ocr_text = _ocr_images(image_urls)
            if ocr_text:
                parts.append(f"[Slides]\n{ocr_text}")

    content = "\n\n".join(parts) or "[no content extracted]"
    tags: list[str] = []
    if content != "[no content extracted]":
        tags = tagging.auto_tag(content)
        cache.cache_set(
            url,
            content=content,
            caption=caption,
            transcript=transcript,
            slides=ocr_text,
            source=_source_from_url(url),
            tags=tags,
        )

    return cache.cache_get(url) or _post_from_parts(
        url,
        content=content,
        caption=caption,
        transcript=transcript,
        slides=ocr_text,
        tags=tags,
    )


def _get_post_for_mode(url: str, lang: str, mode: str) -> tuple[dict, bool, bool]:
    _validate_mode(mode)
    hit = cache.cache_get(url)
    if hit:
        return hit, True, False

    if mode == "caption":
        caption = _get_caption(url)
        return _post_from_parts(
            url,
            content=f"[Caption]\n{caption}" if caption else "[no content extracted]",
            caption=caption,
        ), False, False

    return _fetch_transcript_post(url, lang), False, True


def _post_matches_query(post: dict, query: str) -> bool:
    keywords = [word for word in query.lower().split() if word]
    if not keywords:
        return True
    haystack = " ".join(
        str(post.get(field) or "")
        for field in ("content", "caption", "transcript", "slides", "creator")
    ).lower()
    return any(keyword in haystack for keyword in keywords)


def _fts_candidate_urls(query: str, candidate_urls: list[str]) -> set[str]:
    if not query.strip() or not candidate_urls:
        return set()
    try:
        with cache.get_connection() as conn:
            search.ensure_fts(conn)
            placeholders = ",".join("?" for _ in candidate_urls)
            rows = conn.execute(
                f"""
                SELECT f.url
                FROM transcripts_fts AS f
                WHERE transcripts_fts MATCH ?
                  AND f.url IN ({placeholders})
                """,
                (query, *candidate_urls),
            ).fetchall()
    except Exception:
        return set()
    return {row["url"] for row in rows}


def _filter_video_urls(urls: list[str], query: str) -> tuple[list[dict], dict[str, str]]:
    captions: dict[str, str] = {}
    if not query.strip():
        return [{"url": url, "post": cache.cache_get(url)} for url in urls], captions

    cached_candidates: list[dict] = []
    uncached_urls: list[str] = []
    matches: list[dict] = []

    for video_url in urls:
        post = cache.cache_get(video_url)
        if post:
            cached_candidates.append({"url": video_url, "post": post})
            if _post_matches_query(post, query):
                matches.append({"url": video_url, "post": post})
        else:
            uncached_urls.append(video_url)

    if not matches:
        fts_urls = _fts_candidate_urls(query, [item["url"] for item in cached_candidates])
        matches.extend(item for item in cached_candidates if item["url"] in fts_urls)

    for video_url in uncached_urls:
        caption = _get_caption(video_url)
        captions[video_url] = caption
        if _post_matches_query({"caption": caption}, query):
            matches.append(
                {
                    "url": video_url,
                    "post": _post_from_parts(
                        video_url,
                        content=f"[Caption]\n{caption}" if caption else "[no content extracted]",
                        caption=caption,
                    ),
                }
            )

    return matches, captions


def _fields_need_full_fetch(fields: list[str], mode: str) -> bool:
    if mode in {"full", "summary"} and "content" in fields:
        return True
    return bool(_FULL_TEXT_FIELDS.intersection(fields) - {"content"})


def _build_batch_row(post: dict, fields: list[str], mode: str) -> dict:
    row: dict = {}
    for field in fields:
        if field == "url":
            row["url"] = post.get("url")
        elif field == "content":
            row["content"] = _content_for_mode(post, mode)
        elif field == "posted":
            row["posted"] = post.get("posted_at")
        elif field == "views":
            row["views"] = post.get("view_count")
        elif field == "likes":
            row["likes"] = post.get("likes")
        else:
            row[field] = post.get(field)
    return row


def _bounded_worker_count(max_workers: int, item_count: int) -> int:
    if max_workers < 1:
        raise ValueError("max_workers must be >= 1")
    return min(max_workers, _MAX_BATCH_WORKERS, item_count)


def _fetch_batch_item(
    item: dict,
    *,
    selected_fields: list[str],
    mode: str,
    lang: str,
    needs_full_fetch: bool,
    caption_prefetch: dict[str, str],
) -> tuple[dict, bool, bool]:
    video_url = item["url"]
    post = item.get("post")
    cached = bool(cache.cache_get(video_url))
    fetched = False
    try:
        if needs_full_fetch:
            fetch_mode = (
                "full"
                if _FULL_TEXT_FIELDS.intersection(selected_fields) - {"content"}
                else mode
            )
            post, cached, fetched = _get_post_for_mode(video_url, lang, fetch_mode)
        elif post is None:
            hit = cache.cache_get(video_url)
            if hit:
                post = hit
                cached = True
            else:
                caption = caption_prefetch.get(video_url)
                if caption is None and ("caption" in selected_fields or mode == "caption"):
                    caption = _get_caption(video_url)
                post = _post_from_parts(
                    video_url,
                    content=f"[Caption]\n{caption}" if caption else "[no content extracted]",
                    caption=caption or "",
                )
    except Exception as e:
        post = _post_from_parts(video_url, content=f"[error: {e}]")

    return _build_batch_row(post, selected_fields, mode), cached, fetched


@mcp.tool()
def get_transcript(
    url: str,
    lang: str = "en",
    mode: str = "full",
    include_cache_info: bool = False,
) -> str | dict:
    """Get all text content from a short-form video or image carousel URL.

    Returns a structured string containing any combination of:
    - [Caption]: the post caption written by the creator
    - [Transcript]: speech-to-text from video audio (GPU-accelerated via Whisper)
    - [Slides]: OCR text from image carousel slides

    mode="full" returns complete content, mode="summary" returns the first
    few sentences, and mode="caption" skips audio/OCR work.

    Supports YouTube, YouTube Shorts, TikTok, Instagram Reels, and Instagram carousels.
    """
    post, cached, fetched = _get_post_for_mode(url, lang, mode)
    content = _content_for_mode(post, mode)
    if mode == "caption" and not content:
        content = "[no content extracted]"
    if include_cache_info:
        return {
            "content": content,
            "cached": cached,
            "fetched": fetched,
            "cache_age_days": _cache_age_days(post) if cached else None,
        }
    return content


@mcp.tool()
def get_transcripts_from_page(
    url: str,
    lang: str = "en",
    fields: list[str] | None = None,
    query: str = "",
    mode: str = "full",
    page: int = 1,
    page_size: int = 5,
    max_workers: int = _MAX_BATCH_WORKERS,
) -> dict:
    """Get all text content from every post in an Instagram saved folder, profile, or playlist.

    Pass an Instagram saved collection URL, a profile/reels page, or any yt-dlp-supported
    playlist URL. Returns paginated results with cache-aware fetch stats.
    max_workers bounds concurrent item fetches and is capped at 4.
    """
    _validate_mode(mode)
    selected_fields = _normalize_fields(fields)
    if page < 1:
        raise ValueError("page must be >= 1")
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    if max_workers < 1:
        raise ValueError("max_workers must be >= 1")

    urls = _list_videos_from_page(url)
    if not urls:
        raise RuntimeError("No videos found at that URL")

    filtered, caption_prefetch = _filter_video_urls(urls, query)
    total = len(filtered)
    start = (page - 1) * page_size
    page_items = filtered[start:start + page_size]
    worker_count = _bounded_worker_count(max_workers, len(page_items))
    needs_full_fetch = _fields_need_full_fetch(selected_fields, mode)

    results: list[dict] = []
    cached_count = 0
    fetched_count = 0

    if page_items:
        ordered: list[tuple[dict, bool, bool] | None] = [None] * len(page_items)
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                pool.submit(
                    _fetch_batch_item,
                    item,
                    selected_fields=selected_fields,
                    mode=mode,
                    lang=lang,
                    needs_full_fetch=needs_full_fetch,
                    caption_prefetch=caption_prefetch,
                ): index
                for index, item in enumerate(page_items)
            }
            for future in as_completed(futures):
                ordered[futures[future]] = future.result()

        for row, cached, fetched in ordered:
            if cached:
                cached_count += 1
            if fetched:
                fetched_count += 1
            results.append(row)

    return {
        "results": results,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_unfiltered": len(urls),
        "has_more": start + page_size < total,
        "cached_count": cached_count,
        "fetched_count": fetched_count,
        "query": query,
        "mode": mode,
        "fields": selected_fields,
    }


def _is_collection_url(url: str) -> bool:
    return (
        ("instagram.com" in url and "/saved/" in url)
        or "playlist" in url
        or "list=" in url
    )


@mcp.tool()
def check_cache(url: str) -> dict:
    """Check cache status for a URL or collection without fetching transcripts."""
    if _is_collection_url(url):
        urls = _list_videos_from_page(url)
        cached = sum(1 for video_url in urls if cache.cache_get(video_url))
        uncached = len(urls) - cached
        return {
            "total": len(urls),
            "cached": cached,
            "uncached": uncached,
            "estimated_fetch_time_seconds": uncached * 7,
        }

    hit = cache.cache_get(url)
    return {
        "cached": hit is not None,
        "age_days": _cache_age_days(hit),
    }


@mcp.tool()
def search_cache(query: str, limit: int = 20) -> list:
    """Search cached transcript content and return matching posts."""
    return search.search_cache(query, limit)


@mcp.tool()
def build_wiki(
    output_dir: str = "~/.cache/reel-watcher/wiki",
    open_browser: bool = True,
) -> str:
    """Build the cached transcript wiki and optionally open it in a browser."""
    return wiki_export.build_wiki(output_dir, open_browser)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
