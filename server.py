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
import shutil
import sqlite3
import subprocess
import tempfile
import time
import warnings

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
_SESSION_COOKIE_MAX_AGE_DAYS = 30


class SessionCookieWarning(UserWarning):
    """Warning raised when a browser session cookie is probably stale."""


class SessionCookieError(RuntimeError):
    """Structured error for expired or missing browser session cookies."""

    def __init__(
        self,
        *,
        platform: str,
        reason: str,
        action: str,
        cookie_age_days: int | None = None,
        stderr: str = "",
    ) -> None:
        self.details = {
            "code": "session_cookie_expired",
            "platform": platform,
            "reason": reason,
            "action": action,
        }
        if cookie_age_days is not None:
            self.details["cookie_age_days"] = cookie_age_days
        if stderr:
            self.details["yt_dlp_stderr"] = stderr[:400]

        message = (
            f"{platform.title()} session cookie problem: {reason}. "
            f"{action}"
        )
        super().__init__(message)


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


def _cookie_value(cookie, attr: str, default=None):
    if isinstance(cookie, dict):
        return cookie.get(attr, default)
    return getattr(cookie, attr, default)


def _cookie_timestamp(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None

    if timestamp > 10_000_000_000_000:
        return timestamp / 1_000_000
    if timestamp > 10_000_000_000:
        return timestamp / 1000
    return timestamp


def _cookie_created_at(cookie) -> float | None:
    for attr in ("created_at", "creation_time", "creationTime", "creation_utc"):
        timestamp = _cookie_timestamp(_cookie_value(cookie, attr))
        if timestamp is not None:
            return timestamp

    rest = _cookie_value(cookie, "_rest", None)
    if isinstance(rest, dict):
        for attr in ("created_at", "creation_time", "creationTime", "creation_utc"):
            timestamp = _cookie_timestamp(rest.get(attr))
            if timestamp is not None:
                return timestamp

    return None


def _cookie_to_scrapling(cookie, domain: str) -> dict:
    payload = {
        "name": _cookie_value(cookie, "name", ""),
        "value": _cookie_value(cookie, "value", ""),
        "domain": domain,
        "path": _cookie_value(cookie, "path", "/") or "/",
    }

    expires = _cookie_timestamp(_cookie_value(cookie, "expires"))
    if expires is not None:
        payload["expires"] = expires

    created_at = _cookie_created_at(cookie)
    if created_at is not None:
        payload["created_at"] = created_at

    return payload


def _firefox_cookie_metadata(cookie_file: str, domain_name: str) -> dict[tuple[str, str, str], dict]:
    metadata: dict[tuple[str, str, str], dict] = {}
    try:
        with sqlite3.connect(f"file:{cookie_file}?mode=ro", uri=True) as con:
            rows = con.execute(
                """
                select host, path, name, expiry, creationTime
                from moz_cookies
                where host like ?
                """,
                (f"%{domain_name}%",),
            ).fetchall()
    except sqlite3.DatabaseError:
        return metadata

    for host, path, name, expiry, creation_time in rows:
        details = {}
        expires = _cookie_timestamp(expiry)
        if expires is not None:
            details["expires"] = expires
        created_at = _cookie_timestamp(creation_time)
        if created_at is not None:
            details["created_at"] = created_at
        metadata[(host, path, name)] = details

    return metadata


def _firefox_cookies_for_domain(domain_name: str, cookie_domain: str) -> list[dict]:
    import browser_cookie3
    cookie_file = _find_firefox_cookies()
    raw = list(browser_cookie3.firefox(cookie_file=cookie_file, domain_name=domain_name))
    metadata = _firefox_cookie_metadata(cookie_file, domain_name)

    cookies = []
    for cookie in raw:
        payload = _cookie_to_scrapling(cookie, cookie_domain)
        details = metadata.get(
            (
                _cookie_value(cookie, "domain", ""),
                _cookie_value(cookie, "path", "/") or "/",
                _cookie_value(cookie, "name", ""),
            ),
            {},
        )
        payload.update(details)
        cookies.append(payload)

    return cookies


def _instagram_cookies() -> list[dict]:
    """Load Instagram cookies from the user's Firefox profile."""
    return _firefox_cookies_for_domain("instagram.com", ".instagram.com")


def _tiktok_cookies() -> list[dict]:
    """Load TikTok cookies from the user's Firefox profile."""
    return _firefox_cookies_for_domain("tiktok.com", ".tiktok.com")


def _session_cookie_names(platform: str) -> tuple[str, ...]:
    if platform == "instagram":
        return ("sessionid",)
    if platform == "tiktok":
        return ("sessionid", "sessionid_ss", "sid_tt")
    return ("sessionid",)


def _refresh_session_action(platform: str) -> str:
    host = "instagram.com" if platform == "instagram" else "tiktok.com"
    return (
        f"Open Firefox, go to {host}, log in again if needed, "
        "then retry this request."
    )


def _invisible_authenticated_content_reason(platform: str) -> str:
    return (
        f"no authenticated {platform.title()} content was visible with the "
        "current browser cookies; this usually means the session has expired"
    )


def _find_session_cookie(platform: str, cookies: list[dict]) -> dict | None:
    names = set(_session_cookie_names(platform))
    return next((c for c in cookies if c.get("name") in names and c.get("value")), None)


def _validate_session_cookies(
    platform: str,
    cookies: list[dict],
    *,
    now: float | None = None,
) -> None:
    now = time.time() if now is None else now
    action = _refresh_session_action(platform)
    session_cookie = _find_session_cookie(platform, cookies)

    if session_cookie is None:
        expected = ", ".join(_session_cookie_names(platform))
        raise SessionCookieError(
            platform=platform,
            reason=f"missing required cookie ({expected})",
            action=action,
        )

    expires = _cookie_timestamp(session_cookie.get("expires"))
    if expires is not None and expires <= now:
        raise SessionCookieError(
            platform=platform,
            reason="the browser session cookie is expired",
            action=action,
        )

    created_at = _cookie_timestamp(session_cookie.get("created_at"))
    if created_at is None:
        return

    age_days = int((now - created_at) // 86400)
    if age_days > _SESSION_COOKIE_MAX_AGE_DAYS:
        warnings.warn(
            (
                f"{platform.title()} session cookie is {age_days} days old. "
                f"{action}"
            ),
            SessionCookieWarning,
            stacklevel=2,
        )


def _validate_instagram_session(cookies: list[dict]) -> None:
    _validate_session_cookies("instagram", cookies)


def _validate_tiktok_session(cookies: list[dict]) -> None:
    _validate_session_cookies("tiktok", cookies)


def _yt_dlp_auth_failure(stderr: str) -> bool:
    lowered = stderr.lower()
    markers = (
        "http error 401",
        "http error 403",
        "unauthorized",
        "forbidden",
        "login required",
        "login_required",
        "sign in",
        "not logged in",
        "cookies",
        "private",
    )
    return any(marker in lowered for marker in markers)


def _raise_session_error_from_ytdlp(platform: str, stderr: str) -> None:
    if not _yt_dlp_auth_failure(stderr):
        return

    cookie_loader = _instagram_cookies if platform == "instagram" else _tiktok_cookies
    validator = _validate_instagram_session if platform == "instagram" else _validate_tiktok_session
    try:
        cookies = cookie_loader()
        validator(cookies)
    except SessionCookieError as exc:
        exc.details["yt_dlp_stderr"] = stderr[:400]
        raise exc
    except Exception as exc:
        raise SessionCookieError(
            platform=platform,
            reason=f"could not validate browser cookies ({exc})",
            action=_refresh_session_action(platform),
            stderr=stderr,
        ) from exc

    raise SessionCookieError(
        platform=platform,
        reason="yt-dlp reported an authentication failure",
        action=_refresh_session_action(platform),
        stderr=stderr,
    )


def _platform_from_auth_url(url: str) -> str | None:
    if "instagram.com" in url:
        return "instagram"
    if "tiktok.com" in url:
        return "tiktok"
    return None


def _raise_session_error_if_auth_failure(url: str, stderr: str) -> None:
    platform = _platform_from_auth_url(url)
    if platform is not None:
        _raise_session_error_from_ytdlp(platform, stderr)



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
    if result.returncode != 0:
        _raise_session_error_if_auth_failure(url, result.stderr)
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
        _raise_session_error_if_auth_failure(url, result.stderr)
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

def _get_carousel_image_urls(url: str) -> list[str]:
    from scrapling.fetchers import DynamicFetcher
    cookies = _instagram_cookies()
    _validate_instagram_session(cookies)
    page = DynamicFetcher.fetch(url, headless=True, network_idle=True, cookies=cookies, timeout=20000)
    imgs = page.css('img[src*="t51.82787-15"]::attr(src)').getall()
    image_urls = list(dict.fromkeys(imgs))
    if not image_urls:
        raise SessionCookieError(
            platform="instagram",
            reason=_invisible_authenticated_content_reason("instagram"),
            action=_refresh_session_action("instagram"),
        )
    return image_urls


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
    _validate_instagram_session(cookies)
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
    if not result:
        raise SessionCookieError(
            platform="instagram",
            reason=_invisible_authenticated_content_reason("instagram"),
            action=_refresh_session_action("instagram"),
        )
    return result


def _list_videos_from_page(url: str) -> list[str]:
    if "instagram.com" in url and "/saved/" in url:
        return _list_instagram_collection(url)
    result = subprocess.run(
        _ytdlp("--flat-playlist", "--print", "webpage_url", url),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        _raise_session_error_if_auth_failure(url, result.stderr)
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
        image_urls = _get_carousel_image_urls(url)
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
