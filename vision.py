"""Vision pass over post images using the local claude CLI OAuth session.

The user is already logged into Claude Code on this machine, so we reuse
that session instead of an API key. The CLI reads image files with its
Read tool when invoked non-interactively:

    echo "<prompt with absolute image paths>" | claude -p --allowedTools Read

Tesseract OCR stays the cheap first pass; this module is the escalation.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlparse

import requests

BATCH_SIZE = 4
DEFAULT_TIMEOUT = 180.0
DOWNLOAD_TIMEOUT = 15

DEFAULT_PROMPT = (
    "Use the Read tool to open every image path listed below.\n"
    "For EACH image output exactly this structure:\n"
    "IMAGE N\n"
    "ON SCREEN TEXT:\n"
    "<all text visible in the image, verbatim, preserving layout where "
    "possible; write 'none' if there is no readable text>\n"
    "DESCRIPTION:\n"
    "<one or two sentences on what the image shows>\n\n"
    "Image paths:\n"
)

_USER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
    )
}


# ---------------------------------------------------------------------------
# Cache keyed by image URL hash (repeat runs cost nothing)
# ---------------------------------------------------------------------------

def _cache_path() -> str:
    root = os.environ.get(
        "REEL_WATCHER_CACHE",
        os.path.expanduser("~/.cache/reel-watcher/transcripts.db"),
    )
    return os.path.join(os.path.dirname(root), "vision_results.json")


def _load_cache() -> dict:
    try:
        with open(_cache_path()) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    path = _cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, path)


def download_images(urls: list[str], dest_dir: str) -> list[str]:
    """Download image URLs to files. CDN URLs need no cookies or headers."""
    paths = []
    for i, url in enumerate(urls):
        resp = requests.get(url, headers=_USER_HEADERS, timeout=DOWNLOAD_TIMEOUT)
        resp.raise_for_status()
        ext = ".jpg"
        if "image/png" in resp.headers.get("Content-Type", ""):
            ext = ".png"
        path = os.path.join(dest_dir, f"img_{i:02d}{ext}")
        with open(path, "wb") as f:
            f.write(resp.content)
        paths.append(path)
    return paths


# ---------------------------------------------------------------------------
# Core call
# ---------------------------------------------------------------------------

def _build_prompt(paths: list[str], prompt: str | None) -> str:
    lines = [prompt.rstrip() if prompt else DEFAULT_PROMPT]
    for i, path in enumerate(paths, 1):
        lines.append(f"Image {i}: {path}")
    return "\n".join(lines)


def _run_cli(prompt: str, timeout: float) -> str:
    model = os.environ.get("FILMROOM_VISION_MODEL", "")
    cmd = ["claude", "-p", "--allowedTools", "Read"]
    if model:
        cmd += ["--model", model]
    result = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        lowered = stderr.lower()
        if any(
            marker in lowered
            for marker in ("login", "log in", "oauth", "api key", "credentials")
        ):
            raise RuntimeError(
                "claude CLI is not logged in. Run `claude` once and sign in."
            )
        raise RuntimeError(f"claude CLI failed: {stderr[:300]}")
    return result.stdout.strip()


def _stable_identity(source: str) -> str:
    """Stable identity for cache keys.

    Instagram CDN URLs are signed and rotate their query params (_nc_gid,
    oh, ...) between fetches, so the query string must not be part of the
    key. The path holds the unique media id and is stable. Local files
    key on the normalized path.
    """
    parsed = urlparse(source)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.netloc}{parsed.path}"
    return os.path.normpath(source)


def sources_hash(sources: list[str]) -> str:
    return hashlib.sha256(
        "\n".join(_stable_identity(s) for s in sources).encode()
    ).hexdigest()


def describe_images(
    sources: list[str],
    prompt: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    use_cache: bool = True,
) -> str:
    """Describe images and return structured text.

    Accepts remote image URLs (downloaded to temp files first) or local
    file paths. Results are memoized by the stable identity of the
    sources, so repeat runs cost nothing. Pass use_cache=False to force
    a fresh CLI call.

    Raises RuntimeError when the claude CLI is missing, not logged in,
    or keeps failing after one retry.
    """
    if not sources:
        raise RuntimeError("describe_images called with no image sources")

    if not shutil.which("claude"):
        raise RuntimeError(
            "claude CLI not found on PATH. Install Claude Code to use vision."
        )

    key = None
    if use_cache:
        key = sources_hash(list(sources))
        cache = _load_cache()
        if key in cache:
            return cache[key]

    urls = [s for s in sources if urlparse(s).scheme in ("http", "https")]
    paths = [s for s in sources if s not in urls]
    with tempfile.TemporaryDirectory(prefix="filmroom-vision-") as tmp:
        if urls:
            paths += download_images(urls, tmp)
        result = _describe_files(paths, prompt=prompt, timeout=timeout)

    if key is not None:
        cache = _load_cache()
        cache[key] = result
        _save_cache(cache)
    return result


def _describe_files(
    paths: list[str],
    prompt: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    chunks = [
        paths[i : i + BATCH_SIZE] for i in range(0, len(paths), BATCH_SIZE)
    ]
    outputs = []
    for chunk in chunks:
        text = ""
        last_error = None
        for attempt in range(2):  # one retry on transient failure
            try:
                text = _run_cli(_build_prompt(chunk, prompt), timeout)
                break
            except subprocess.TimeoutExpired:
                last_error = RuntimeError(
                    f"claude CLI timed out after {timeout:.0f}s"
                )
                text = ""
            except RuntimeError as e:
                last_error = e
                text = ""
                if "not logged in" in str(e) or "not found" in str(e):
                    raise
        if not text.strip():
            raise last_error or RuntimeError("claude CLI returned empty output")
        outputs.append(text)

    return "\n\n".join(outputs)


# ---------------------------------------------------------------------------
# Flagging: which cached posts need the vision escalation?
# ---------------------------------------------------------------------------

def looks_like_garbage(text: str) -> bool:
    """True when OCR output is empty or mostly junk."""
    stripped = text.strip().replace("\x0c", "").strip()
    if len(stripped) < 4:
        return True
    alnum = sum(c.isalnum() or c.isspace() for c in stripped)
    return alnum / len(stripped) < 0.6


def needs_vision(post: dict) -> bool:
    """Music reels with on-screen text, or OCR that came back empty/garbage."""
    # The ingest pipeline flags music reels and low-confidence transcripts
    # at the moment it sees them; trust that first.
    if post.get("needs_vision"):
        return True

    slides = post.get("slides") or ""
    transcript = post.get("transcript") or ""

    # OCR ran but produced junk (dark backgrounds, decorative fonts).
    if slides.strip() and looks_like_garbage(slides):
        return True
    # Nothing was read from the images and no speech was transcribed:
    # a music reel whose on-screen meaning is completely uncaptured.
    if not transcript.strip() and not slides.strip():
        return True
    return False


# ---------------------------------------------------------------------------
# Pipeline pass over cached posts
# ---------------------------------------------------------------------------

def get_image_urls(post: dict) -> list[str]:
    """Image URLs stored at ingest time.

    Falls back to a headless browser scrape only for posts ingested before
    image URLs were recorded. That fallback is slow and fragile; a clear
    warning is printed when it happens so it stays visible.
    """
    stored = post.get("image_urls") or []
    if isinstance(stored, str):
        import json

        try:
            stored = json.loads(stored)
        except ValueError:
            stored = []
    if stored:
        return list(stored)

    print(
        f"[reel-watcher] vision: WARNING no stored image_urls for "
        f"{post['url']}; falling back to headless browser scrape. "
        f"Re-ingest this post to fix it permanently.",
        file=sys.stderr,
    )
    from instagram import get_carousel_image_urls

    return get_carousel_image_urls(post["url"])


def _load_posts() -> list[dict]:
    import cache

    with cache.get_connection() as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(transcripts)")}
        extra = [
            name for name in ("vision", "image_urls", "needs_vision")
            if name in columns
        ]
        extra_sql = "".join(f", {name}" for name in extra)
        rows = conn.execute(
            f"""
            SELECT url, source, caption, transcript, slides, content{extra_sql}
            FROM transcripts ORDER BY fetched_at DESC
            """
        ).fetchall()
    posts = []
    for row in rows:
        post = dict(row)
        post.setdefault("vision", "")
        post.setdefault("image_urls", "")
        post.setdefault("needs_vision", 0)
        posts.append(post)
    return posts


def _update_post(url: str, vision_text: str, content: str) -> None:
    import cache
    import search

    with cache.get_connection() as conn:
        search.ensure_fts(conn)
        conn.execute(
            "UPDATE transcripts SET vision = ?, content = ? WHERE url = ?",
            (vision_text, content, url),
        )


def vision_pass(limit: int = 20, only_flagged: bool = True) -> dict:
    """Run describe_images over cached posts, flagged ones first.

    Returns counts; never raises on individual post failures.
    """
    posts = _load_posts()

    def already_done(p: dict) -> bool:
        return bool((p.get("vision") or "").strip())

    considered = 0
    already_done_count = 0
    flagged, rest = [], []
    for post in posts:
        if "instagram.com" not in (post["url"] or ""):
            continue
        considered += 1
        if already_done(post):
            already_done_count += 1
            continue
        (flagged if needs_vision(post) else rest).append(post)

    queue = flagged if only_flagged else flagged + rest
    queue = queue[:limit]

    processed, failed, skipped = 0, 0, 0
    errors = []
    for post in queue:
        try:
            urls = get_image_urls(post)
        except Exception as e:
            failed += 1
            errors.append(f"{post['url']}: {e}")
            continue
        if not urls:
            skipped += 1
            continue
        try:
            vision_text = describe_images(urls)
        except Exception as e:
            failed += 1
            errors.append(f"{post['url']}: {e}")
            continue

        content = (post["content"] or "").rstrip()
        content = f"{content}\n\n[Vision]\n{vision_text}" if content else f"[Vision]\n{vision_text}"
        _update_post(post["url"], vision_text, content)
        processed += 1

    remaining_flagged = max(0, len(flagged) - min(len(flagged), limit))
    return {
        "processed": processed,
        "failed": failed,
        "skipped": skipped,
        "considered": considered,
        "already_done": already_done_count,
        "unflagged_available": len(rest),
        "flagged_total": len(flagged),
        "flagged_remaining": remaining_flagged,
        "errors": errors,
    }
