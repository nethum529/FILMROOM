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
import tempfile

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


def urls_hash(urls: list[str]) -> str:
    return hashlib.sha256("\n".join(urls).encode()).hexdigest()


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


def describe_images(
    paths: list[str],
    prompt: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Send up to BATCH_SIZE images per CLI call and return structured text.

    Raises RuntimeError when the claude CLI is missing, not logged in, or
    keeps failing after one retry.
    """
    if not paths:
        raise RuntimeError("describe_images called with no image paths")

    if not shutil.which("claude"):
        raise RuntimeError(
            "claude CLI not found on PATH. Install Claude Code to use vision."
        )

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


def describe_images_cached(urls: list[str], prompt: str | None = None) -> str:
    """describe_images over remote URLs, memoized by the URL list hash."""
    if not shutil.which("claude"):
        raise RuntimeError(
            "claude CLI not found on PATH. Install Claude Code to use vision."
        )

    key = urls_hash(list(urls))
    cache = _load_cache()
    if key in cache:
        return cache[key]

    with tempfile.TemporaryDirectory(prefix="filmroom-vision-") as tmp:
        paths = download_images(urls, tmp)
        result = describe_images(paths, prompt=prompt)

    cache[key] = result
    _save_cache(cache)
    return result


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
    """Stored carousel slide / cover URLs, or a scrape fallback."""
    stored = post.get("image_urls") or []
    if stored:
        return list(stored)
    from instagram import get_carousel_image_urls

    return get_carousel_image_urls(post["url"])


def _load_posts() -> list[dict]:
    import cache

    with cache.get_connection() as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(transcripts)")]
        vision_col = ", vision" if "vision" in columns else ""
        rows = conn.execute(
            f"""
            SELECT url, source, caption, transcript, slides, content{vision_col}
            FROM transcripts ORDER BY fetched_at DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def _update_post(url: str, vision_text: str, content: str) -> None:
    import cache
    import search

    with cache.get_connection() as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(transcripts)")]
        if "vision" not in columns:
            conn.execute("ALTER TABLE transcripts ADD COLUMN vision TEXT DEFAULT ''")
            columns.append("vision")
        search.ensure_fts(conn)
        sets = ", ".join(f"{c} = ?" for c in ("vision", "content"))
        conn.execute(
            f"UPDATE transcripts SET {sets} WHERE url = ?",
            (vision_text, content, url),
        )


def vision_pass(limit: int = 20, only_flagged: bool = True) -> dict:
    """Run describe_images over cached posts, flagged ones first.

    Returns counts; never raises on individual post failures.
    """
    posts = _load_posts()

    def already_done(p: dict) -> bool:
        return bool((p.get("vision") or "").strip())

    flagged, rest = [], []
    for post in posts:
        if "instagram.com" not in (post["url"] or ""):
            continue
        if already_done(post):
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
            vision_text = describe_images_cached(urls)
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
        "flagged_total": len(flagged),
        "flagged_remaining": remaining_flagged,
        "errors": errors,
    }
