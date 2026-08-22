import os
import sys

# The CUDA 12 runtime re-exec must happen before ctranslate2 loads.
import cuda_compat

cuda_compat.ensure()

import glob
import io
import re
import subprocess
import tempfile

import ctranslate2
import requests as _requests
from mcp.server.fastmcp import FastMCP

import cache
import cookies
import ig_api
import ingest
import instagram
import search
import tagging
import vision
import wiki_export
import x

mcp = FastMCP("reel-watcher")

_DEVICE = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
_COMPUTE_TYPE = "float16" if _DEVICE == "cuda" else "int8"
_WHISPER_MODEL = "small" if _DEVICE == "cuda" else "base"


# ---------------------------------------------------------------------------
# yt-dlp command
# ---------------------------------------------------------------------------

def _ytdlp(*args: str, url: str | None = None) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp"]
    if url and cookies.needs_cookies(url):
        cmd += cookies.ytdlp_cookie_args()
    return cmd + list(args)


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
        _ytdlp("--print", "description", url, url=url),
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
            url=url,
        ),
        capture_output=True, text=True,
    )

    srt_files = glob.glob(os.path.join(tmp, "*.srt"))
    if srt_files:
        return _clean_srt(open(srt_files[0]).read()), False

    audio_template = os.path.join(tmp, "audio.%(ext)s")
    result = subprocess.run(
        _ytdlp(
            "-x", "--audio-format", "mp3", "--output", audio_template, url,
            url=url,
        ),
        capture_output=True, text=True,
    )

    if result.returncode != 0:
        return "", "No video formats found" in result.stderr

    audio_files = glob.glob(os.path.join(tmp, "audio.*"))
    if not audio_files:
        return "", False

    from faster_whisper import WhisperModel
    model = WhisperModel(_WHISPER_MODEL, device=_DEVICE, compute_type=_COMPUTE_TYPE)
    segments, _ = model.transcribe(audio_files[0], language=lang)
    return " ".join(s.text.strip() for s in segments), False


# ---------------------------------------------------------------------------
# Carousel image OCR
# ---------------------------------------------------------------------------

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

def _list_videos_from_page(url: str) -> list[str]:
    if "instagram.com" in url and "/saved/" in url:
        return instagram.list_collection(url)
    result = subprocess.run(
        _ytdlp("--flat-playlist", "--print", "webpage_url", url, url=url),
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
    if x.is_x_url(url):
        return "x"
    if "youtube.com" in url or "youtu.be" in url:
        return "youtube"
    return ""


def _is_instagram_post_url(url: str) -> bool:
    return bool(re.search(r"instagram\.com/(?:p|reel|tv)/[A-Za-z0-9_-]+", url))


@mcp.tool()
def get_transcript(url: str, lang: str = "en") -> str:
    """Get all text content from a short-form video or image carousel URL.

    Returns a structured string containing any combination of:
    - [Caption]: the post caption written by the creator
    - [Transcript]: speech-to-text from video audio (GPU-accelerated via Whisper)
    - [Slides]: OCR text from image carousel slides

    Supports YouTube, YouTube Shorts, TikTok, Instagram Reels, and Instagram carousels.
    """
    hit = cache.cache_get(url)
    if hit:
        return hit["content"]

    # Instagram post/reel URLs go through the private API pipeline.
    if _is_instagram_post_url(url):
        try:
            record = ingest.process_single_url(url, lang=lang)
            if record["status"] != "failed":
                cached = cache.cache_get(url) or cache.cache_get(record["url"])
                if cached:
                    return cached["content"]
        except Exception as e:
            print(f"[reel-watcher] API path failed for {url}: {e}", file=sys.stderr)

    parts: list[str] = []

    caption = _get_caption(url)
    if caption:
        parts.append(f"[Caption]\n{caption}")

    ocr_text = ""
    with tempfile.TemporaryDirectory() as tmp:
        transcript, is_carousel = _get_video_transcript(url, lang, tmp)

    if transcript and transcript.strip() != "[no speech detected]":
        parts.append(f"[Transcript]\n{transcript}")
    elif is_carousel:
        image_urls = instagram.get_carousel_image_urls(url)
        if image_urls:
            ocr_text = _ocr_images(image_urls)
            if ocr_text:
                parts.append(f"[Slides]\n{ocr_text}")

    content = "\n\n".join(parts) or "[no content extracted]"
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

    return content


@mcp.tool()
def get_transcripts_from_page(url: str, lang: str = "en") -> list:
    """Get all text content from every post in an Instagram saved folder, profile, or playlist.

    Pass an Instagram saved collection URL, a profile/reels page, or any yt-dlp-supported
    playlist URL. Returns a list of {url, content} dicts.
    """
    urls = _list_videos_from_page(url)
    if not urls:
        raise RuntimeError("No videos found at that URL")

    results = []
    for video_url in urls:
        try:
            content = get_transcript(video_url, lang=lang)
        except Exception as e:
            content = f"[error: {e}]"
        results.append({"url": video_url, "content": content})

    return results


@mcp.tool()
def list_saved_folders() -> list:
    """List Instagram saved folders (collections) with names, ids, and counts."""
    return ig_api.list_collections()


@mcp.tool()
def index_saved_folder(folder: str, force: bool = False, limit: int = 0) -> dict:
    """Ingest every post of one Instagram saved folder into the cache.

    Accepts the folder name, the collection URL, or the numeric collection id.
    Processes posts sequentially and paginates until the folder is exhausted.
    Pass limit > 0 to cap how many posts are processed (e.g. a quick first
    run on a large folder). Returns {collection_id, total, new, skipped,
    failed, seconds}.
    """
    return ingest.ingest_collection(folder, force=force, limit=limit)


@mcp.tool()
def run_vision_pass(limit: int = 20, only_flagged: bool = True) -> str:
    """Describe post images with a Claude vision model via the local claude CLI.

    Walks cached Instagram posts, downloads their carousel slides / covers /
    video first frames, transcribes on-screen text verbatim and describes the
    image, then stores it in the searchable content. Posts whose OCR came
    back empty or garbage (music reels with on-screen text) are processed
    first. Requires being logged into Claude Code; costs no API credits.
    """
    result = vision.vision_pass(limit=limit, only_flagged=only_flagged)
    lines = [
        f"vision pass done: {result['processed']} processed, "
        f"{result['failed']} failed, {result['skipped']} skipped",
        f"considered {result['considered']} instagram posts: "
        f"{result['flagged_total']} flagged (empty or garbage OCR, or "
        f"flagged at ingest), {result['unflagged_available']} not flagged "
        f"(OCR and transcript look usable), {result['already_done']} "
        f"already have vision text",
        f"flagged posts left for future runs: {result['flagged_remaining']}",
    ]
    if only_flagged and result["flagged_total"] == 0:
        lines.append(
            "nothing was flagged: every considered post had usable OCR text "
            "and a real transcript. Flagging is deliberately conservative; "
            "call run_vision_pass with only_flagged=false to run the full "
            "vision pass over unflagged posts too."
        )
    for err in result["errors"]:
        lines.append(f"- {err}")
    return "\n".join(lines)


@mcp.tool()
def search_cache(query: str, limit: int = 20, mode: str = "hybrid") -> dict:
    """Search cached transcript content. Returns snippets and metadata, never full text.

    Modes:
    - hybrid (default): keyword + semantic matches merged with reciprocal rank fusion
    - keyword: SQLite FTS5 full-text search only
    - semantic: embedding similarity only

    Each result has url, source, tags, score, and snippet. Use get_post(url)
    to fetch the full content of a promising result.
    """
    mode = mode if mode in ("hybrid", "keyword", "semantic") else "hybrid"

    ready, reason = search.semantic_ready()
    semantic_info: dict = {"available": ready}
    if not ready:
        semantic_info["reason"] = reason

    if mode == "keyword":
        results = search.keyword_search(query, limit)
    elif mode == "semantic":
        results = search.semantic_search(query, limit) if ready else []
    else:
        results = search.hybrid_search(query, limit)

    return {
        "query": query,
        "mode": mode,
        "semantic": semantic_info,
        "results": results,
    }


@mcp.tool()
def get_post(url: str) -> dict:
    """Get the full cached content for one post found via search_cache.

    Returns the complete record: content, caption, transcript, slides,
    creator, tags, source, and fetch metadata. Use this to drill into a
    post after finding it with search_cache.
    """
    post = cache.cache_get(url)
    if post is None:
        return {"error": f"not in cache: {url}"}
    return post


@mcp.tool()
def reindex_search() -> dict:
    """Rebuild search indexes: embed any cached posts missing vectors.

    Run this after bulk imports or when search results seem to miss recent
    saves. Reports how many rows were embedded or skipped per indexer.
    """
    return search.reindex_search()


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
