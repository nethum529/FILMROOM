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
# Transcript formatting
# ---------------------------------------------------------------------------

_SRT_TIMESTAMP_RE = re.compile(
    r"^\s*(\d{1,2}:)?\d{1,2}:\d{2}[,.]\d{1,3}\s+-->\s+"
    r"(\d{1,2}:)?\d{1,2}:\d{2}[,.]\d{1,3}"
)
_LEADING_TIMESTAMP_RE = re.compile(r"^\[(?:\d{2}:)?\d{2}:\d{2}\]\s*")


def _format_timestamp(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"[{hours:02d}:{minutes:02d}:{secs:02d}]"
    return f"[{minutes:02d}:{secs:02d}]"


def _parse_srt_timestamp(value: str) -> float:
    pieces = value.strip().split()
    if not pieces:
        return 0.0
    time_part = pieces[0].replace(",", ".")
    parts = time_part.split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = parts
        elif len(parts) == 2:
            hours = "0"
            minutes, seconds = parts
        else:
            return 0.0
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except ValueError:
        return 0.0


def _parse_srt_cues(content: str) -> list[tuple[float, str]]:
    cues: list[tuple[float, str]] = []
    start: float | None = None
    text_lines: list[str] = []

    def flush() -> None:
        nonlocal start, text_lines
        if start is not None and text_lines:
            text = " ".join(line.strip() for line in text_lines if line.strip())
            if text:
                cues.append((start, text))
        start = None
        text_lines = []

    skip_timestamp = False
    for line in content.split("\n"):
        line = line.strip()
        if not line:
            flush()
            continue
        if start is None and line.isdigit():
            skip_timestamp = True
            continue
        if _SRT_TIMESTAMP_RE.match(line):
            flush()
            start_text = line.split("-->", 1)[0]
            start = _parse_srt_timestamp(start_text)
            skip_timestamp = False
            continue
        if skip_timestamp:
            skip_timestamp = False
        text_lines.append(line)
    flush()
    return cues


def _plain_srt_text(content: str) -> list[str]:
    text_lines: list[str] = []
    skip_timestamp = False
    for line in content.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.isdigit():
            skip_timestamp = True
            continue
        if skip_timestamp and _SRT_TIMESTAMP_RE.match(line):
            skip_timestamp = False
            continue
        if _SRT_TIMESTAMP_RE.match(line):
            continue
        if skip_timestamp:
            skip_timestamp = False
        text_lines.append(line)
    return text_lines


def _dedupe_overlapping_words(texts: list[str]) -> list[str]:
    deduped: list[str] = []

    # YouTube rolling captions repeat phrases across overlapping blocks —
    # skip any word sequence already present at the tail of our result.
    result: list[str] = []
    for text in texts:
        words = text.split()
        new_words: list[str] = []
        i = 0
        while i < len(words):
            if result:
                skipped = False
                for overlap in range(min(20, len(result), len(words) - i), 1, -1):
                    if result[-overlap:] == words[i:i + overlap]:
                        i += overlap
                        skipped = True
                        break
                if skipped:
                    continue
                result.append(words[i])
                new_words.append(words[i])
                i += 1
            else:
                result.append(words[i])
                new_words.append(words[i])
                i += 1
        deduped.append(" ".join(new_words))
    return deduped


def _clean_srt(content: str, *, timestamps: bool = False) -> str:
    cues = _parse_srt_cues(content)
    if not cues:
        return " ".join(_plain_srt_text(content))

    deduped_texts = _dedupe_overlapping_words([text for _, text in cues])
    if timestamps:
        lines = [
            f"{_format_timestamp(start)} {text}"
            for (start, _), text in zip(cues, deduped_texts)
            if text
        ]
        return "\n".join(lines)
    return " ".join(text for text in deduped_texts if text)


def _format_whisper_segments(segments, *, timestamps: bool = False) -> str:
    lines: list[str] = []
    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        if timestamps:
            lines.append(f"{_format_timestamp(segment.start)} {text}")
        else:
            lines.append(text)
    if timestamps:
        return "\n".join(lines)
    return " ".join(lines)


def _has_speech_text(transcript: str) -> bool:
    lines = transcript.splitlines() or [transcript]
    spoken_lines = [
        _LEADING_TIMESTAMP_RE.sub("", line).strip()
        for line in lines
        if line.strip()
    ]
    return any(line and line != "[no speech detected]" for line in spoken_lines)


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

def _get_video_transcript(
    url: str,
    lang: str,
    tmp: str,
    *,
    timestamps: bool = False,
) -> tuple[str, bool]:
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
        with open(srt_files[0], encoding="utf-8") as srt:
            return _clean_srt(srt.read(), timestamps=timestamps), False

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

    from faster_whisper import WhisperModel
    model = WhisperModel(_WHISPER_MODEL, device=_DEVICE, compute_type=_COMPUTE_TYPE)
    segments, _ = model.transcribe(audio_files[0], language=lang)
    return _format_whisper_segments(segments, timestamps=timestamps), False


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


@mcp.tool()
def get_transcript(url: str, lang: str = "en", timestamps: bool = False) -> str:
    """Get all text content from a short-form video or image carousel URL.

    Returns a structured string containing any combination of:
    - [Caption]: the post caption written by the creator
    - [Transcript]: speech-to-text from video audio (GPU-accelerated via Whisper)
    - [Slides]: OCR text from image carousel slides

    Set timestamps=True to prefix each transcript line with its start time.
    Supports YouTube, YouTube Shorts, TikTok, Instagram Reels, and Instagram carousels.
    """
    hit = None if timestamps else cache.cache_get(url)
    if hit:
        return hit["content"]

    parts: list[str] = []

    caption = _get_caption(url)
    if caption:
        parts.append(f"[Caption]\n{caption}")

    ocr_text = ""
    with tempfile.TemporaryDirectory() as tmp:
        transcript, is_carousel = _get_video_transcript(
            url,
            lang,
            tmp,
            timestamps=timestamps,
        )

    if transcript and _has_speech_text(transcript):
        parts.append(f"[Transcript]\n{transcript}")
    elif is_carousel:
        image_urls = _get_carousel_image_urls(url)
        if image_urls:
            ocr_text = _ocr_images(image_urls)
            if ocr_text:
                parts.append(f"[Slides]\n{ocr_text}")

    content = "\n\n".join(parts) or "[no content extracted]"
    if content != "[no content extracted]" and not timestamps:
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
def get_transcripts_from_page(
    url: str,
    lang: str = "en",
    timestamps: bool = False,
) -> list:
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
            content = get_transcript(video_url, lang=lang, timestamps=timestamps)
        except Exception as e:
            content = f"[error: {e}]"
        results.append({"url": video_url, "content": content})

    return results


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
