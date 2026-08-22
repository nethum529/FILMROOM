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

try:  # mcp 2.x moved FastMCP; the API we use is unchanged.
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

import cache
import cookies
import ig_api
import ingest
import instagram
import output_config as _cfg
import output_schemas as schemas
import search
import tagging
import vision
import x
import x_api
import x_ingest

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


# Common yt-dlp failures mapped to short plain messages for agents.
# Ordered: rate limiting first, then login, then geo, then gone.
_YTDLP_ERROR_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    (
        "Rate limited by the site. Wait a bit and try again.",
        ("http error 429", "too many requests", "rate limit"),
    ),
    (
        "Login required. The site wants a logged-in session; "
        "check that the browser profile has valid cookies.",
        (
            "login required",
            "please log in",
            "sign in to confirm",
            "requires authentication",
            "--cookies-from-browser",
        ),
    ),
    (
        "Geo blocked. This content is not available from this region.",
        (
            "not available in your country",
            "blocked it in your country",
            "geo-restricted",
            "not available from your location",
        ),
    ),
    (
        "Video unavailable. It was removed, made private, or never existed.",
        (
            "video unavailable",
            "has been removed",
            "is unavailable",
            "private video",
            "does not exist",
            "no longer available",
            "content is not available",
        ),
    ),
]


def _friendly_ytdlp_error(stderr: str) -> str | None:
    """Match common yt-dlp stderr text to a short plain message, or None."""
    lowered = (stderr or "").lower()
    for message, needles in _YTDLP_ERROR_PATTERNS:
        if any(needle in lowered for needle in needles):
            return message
    return None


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
        friendly = _friendly_ytdlp_error(result.stderr)
        if friendly:
            raise RuntimeError(f"Failed to list videos: {friendly}")
        raise RuntimeError(f"Failed to list videos: {result.stderr[:400]}")
    return [u.strip() for u in result.stdout.strip().splitlines() if u.strip()]


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

def _run_version(cmd: list[str]) -> tuple[bool, str]:
    """Run a version probe command. Returns (ok, version line or error)."""
    label = os.path.basename(cmd[0])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return False, f"{label} not found in PATH"
    except subprocess.TimeoutExpired:
        return False, f"{label} did not answer within 30 seconds"
    except OSError as exc:
        return False, f"{label} could not be started: {exc}"
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines() or ["unknown failure"]
        return False, lines[0]
    out = result.stdout.strip() or result.stderr.strip()
    if not out:
        return True, "ok"
    return True, out.splitlines()[0]


def _health_ffmpeg() -> dict:
    ok, info = _run_version(["ffmpeg", "-version"])
    return {"ok": ok, **({"version": info} if ok else {"error": info})}


def _health_tesseract() -> dict:
    ok, info = _run_version(["tesseract", "--version"])
    return {"ok": ok, **({"version": info} if ok else {"error": info})}


def _health_ytdlp() -> dict:
    ok, info = _run_version([sys.executable, "-m", "yt_dlp", "--version"])
    return {"ok": ok, **({"version": info} if ok else {"error": info})}


def _health_cuda_whisper() -> dict:
    try:
        gpu_count = ctranslate2.get_cuda_device_count()
    except Exception as exc:
        return {"ok": False, "error": f"CUDA probe failed: {exc}"}
    info: dict = {
        "ok": True,
        "cuda_available": gpu_count > 0,
        "cuda_gpu_count": gpu_count,
        "whisper_device": _DEVICE,
        "whisper_model": _WHISPER_MODEL,
        "whisper_compute_type": _COMPUTE_TYPE,
    }
    if gpu_count == 0:
        info["note"] = "No CUDA device found. Whisper runs on CPU, which is slower."
    return info


def _health_cookie_profile() -> dict:
    source = cookies.cookie_source()
    spec = source["spec"]
    profile_dir = source["profile_dir"]
    if not spec:
        return {
            "ok": False,
            "error": (
                "No cookie source found. Log into sites in a supported browser "
                f"or set REEL_WATCHER_COOKIE_PROFILE."
            ),
        }
    info = {"ok": True, "source": spec}
    if profile_dir:
        info["profile"] = profile_dir
    return info


def _health_instagram_session() -> dict:
    profile_dir = cookies.cookie_source()["profile_dir"]
    if not profile_dir:
        return {
            "found": False,
            "error": (
                "No Firefox-family profile resolved, so no instagram.com "
                "sessionid could be looked up."
            ),
        }
    found = cookies.has_instagram_session()
    if found:
        return {"found": True}
    return {
        "found": False,
        "error": (
            f"No instagram.com sessionid in {profile_dir}. "
            "Log into Instagram with that browser profile."
        ),
    }


def _health_x_auth_token() -> dict:
    try:
        rows = cookies.get_cookies_for_domain("x.com")
    except Exception as exc:
        return {"found": False, "error": str(exc)}
    if any(row["name"] == "auth_token" for row in rows):
        return {"found": True}
    return {
        "found": False,
        "error": (
            "No x.com auth_token in the resolved browser profile. "
            "Log into x.com with that browser profile."
        ),
    }


def _health_cache_db() -> dict:
    path = cache.cache_path()
    try:
        conn = cache.get_connection()
        try:
            rows = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:
        return {
            "path": path,
            "ok": False,
            "error": f"Cache database is not usable: {exc}",
        }
    return {"path": path, "rows": rows, "ok": True}


_HEALTH_CHECKS: list[tuple[str, object]] = [
    ("ffmpeg", _health_ffmpeg),
    ("tesseract", _health_tesseract),
    ("ytdlp", _health_ytdlp),
    ("cuda_whisper", _health_cuda_whisper),
    ("cookie_profile", _health_cookie_profile),
    ("instagram_session", _health_instagram_session),
    ("x_auth_token", _health_x_auth_token),
    ("cache_db", _health_cache_db),
]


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


def _is_x_status_url(url: str) -> bool:
    return bool(re.search(r"(?:x|twitter)\.com/[^/]+/status(?:es)?/\d+", url))


def _normalize_x_status_url(url: str) -> str:
    """Canonical https://x.com/<user>/status/<id> form, query dropped.

    Pastes often carry ?s=20 tracking params; the ingestion pipeline
    caches under the clean URL.
    """
    match = re.search(r"((?:x|twitter)\.com/[^/]+/status(?:es)?/\d+)", url)
    return f"https://{match.group(1)}" if match else url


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

    # X status URLs are cached under their canonical form; normalize
    # before the lookup so tracking params do not cause re-ingestion.
    if _is_x_status_url(url):
        url = _normalize_x_status_url(url)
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

    # X status URLs go through the GraphQL pipeline. The canonical cache
    # key is the x.com/<user>/status/<id> form, so look the record up by
    # the URL the pipeline returned.
    if _is_x_status_url(url):
        try:
            record = x_ingest.process_single_url(url)
            if record["status"] != "failed":
                cached = cache.cache_get(record["url"])
                if cached:
                    return cached["content"]
        except Exception as e:
            print(f"[reel-watcher] X path failed for {url}: {e}", file=sys.stderr)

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
    """Ingest Instagram saved posts into the cache.

    folder="all" (case-insensitive) ingests the ENTIRE saved library in
    one pass from the All Posts feed. This is the normal way to index a
    whole library: it is faster than walking folders one by one, and
    every item still carries saved_collection_ids, so folder membership
    is preserved for later search_cache(folder=...) queries.
    Any other value targets a single folder: its name, the collection
    URL, or the numeric collection id. The literal string "all" is
    reserved and can never mean a folder name: if you have a real saved
    folder named "all", index it by its numeric id instead.
    Posts are processed sequentially and already-cached ones are
    skipped unless force=true. Pass limit > 0 to cap how many posts are
    processed (e.g. a quick first run on a large library). Returns
    {collection_id, total, new, skipped, failed, seconds}.
    """
    return ingest.ingest_collection(folder, force=force, limit=limit)


@mcp.tool()
def list_x_bookmark_folders() -> list:
    """List X (Twitter) bookmark folders with names and ids.

    Raises a clear error when the account cannot use bookmark collections
    (X restricts them). All-bookmarks indexing keeps working in that
    case; only named folders become unavailable.
    """
    return x_api.list_bookmark_folders()


@mcp.tool()
def index_x_bookmarks(folder: str = "", force: bool = False, limit: int = 0) -> dict:
    """Ingest every tweet from X bookmarks into the cache.

    Ingests all bookmarks by default; that path always works. Pass a
    folder name to restrict to one folder. When the account cannot use
    bookmark collections, a folder request falls back to all bookmarks
    and says so in the returned note. Returns {folder, total, new,
    skipped, failed, seconds} plus an optional note.
    """
    return x_ingest.ingest_bookmarks(folder, force=force, limit=limit)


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


def _cap_snippet(text: str) -> str:
    """Word-boundary cut of a search snippet to the configured budget."""
    limit = _cfg.SEARCH_SNIPPET_MAX_CHARS
    text = text or ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:") + "..."


@mcp.tool()
def search_cache(
    query: str, limit: int = 20, mode: str = "hybrid", folder: str = ""
) -> dict:
    """Search cached transcript content. Returns snippets and metadata, never full text.

    CHEAP first step: snippets are capped at SEARCH_SNIPPET_MAX_CHARS
    (default 200) characters, so scan many results here and only then
    drill into promising posts with get_post (capped overview, call it
    first), escalating to get_post_section for exact wording.

    Modes:
    - hybrid (default): keyword + semantic matches merged with reciprocal rank fusion
    - keyword: SQLite FTS5 full-text search only
    - semantic: embedding similarity only

    Each result has url, source, tags, score, and snippet.

    folder restricts results to one Instagram saved folder by NAME
    (case-insensitive, substring match also works; a collection URL or
    numeric id is accepted too). An unknown folder name raises an error
    listing the closest real folder names instead of silently returning
    nothing. Every result carries folders: the NAMES of all saved
    folders the post belongs to.
    """
    mode = mode if mode in ("hybrid", "keyword", "semantic") else "hybrid"

    folder_id = None
    matched_name = ""
    if folder.strip():
        collection = ingest.resolve_collection(folder)
        folder_id = collection["id"]
        matched_name = collection["name"]

    ready, reason = search.semantic_ready()
    semantic_info: dict = {"available": ready}
    if not ready:
        semantic_info["reason"] = reason

    if mode == "keyword":
        results = search.keyword_search(query, limit, folder_id=folder_id)
    elif mode == "semantic":
        results = (
            search.semantic_search(query, limit, folder_id=folder_id)
            if ready
            else []
        )
    else:
        results = search.hybrid_search(query, limit, folder_id=folder_id)

    envelope: dict = {
        "query": query,
        "mode": mode,
        "semantic": semantic_info,
        "results": [
            {**r, "snippet": _cap_snippet(r["snippet"])} if "snippet" in r else r
            for r in results
        ],
    }
    if folder_id is not None:
        envelope["folder"] = {"requested": folder, "matched": matched_name}
    return envelope


# ---------------------------------------------------------------------------
# Structured post tools (t10): one capped default, three uncapped escalations
# ---------------------------------------------------------------------------

def _cached_post_or_raise(url: str) -> dict:
    """Cache row for the structured read tools; X URLs normalized.

    Raises instead of ingesting: these tools are cheap database reads.
    """
    post = cache.cache_get(url)
    if post is None and _is_x_status_url(url):
        post = cache.cache_get(_normalize_x_status_url(url))
    if post is None:
        raise ValueError(
            f"not in cache: {url}. Call get_transcript({url!r}) once to "
            "fetch and cache it, then retry."
        )
    return post


def _transcript_state(post: dict) -> tuple[bool, str]:
    """(available, note). Placeholders are missing content, not text."""
    raw = (post.get("transcript") or "").strip()
    if not raw:
        return False, "no transcript was captured for this post"
    if raw.startswith("[no speech]"):
        return False, "the audio has no speech"
    if raw.startswith("[music"):
        return False, f"music-only reel ({raw})"
    return True, ""


_SLIDE_HEADER_RE = re.compile(r"\[Slide (\d+)\]\s*\n?")


def _slide_records(post: dict) -> tuple[list[dict], str]:
    """Per-slide {index, alt, ocr} plus a note about legacy storage.

    Rows ingested after t10 carry slides_json written at ingest. Older
    rows only have the flattened slides text; parse it back out (alt and
    OCR merged) and say so plainly in the note.
    """
    stored = post.get("slides_json")
    if stored:
        return list(stored), ""
    text = post.get("slides") or ""
    if not text.strip():
        return [], ""
    matches = list(_SLIDE_HEADER_RE.finditer(text))
    records: list[dict] = []
    if matches:
        for i, match in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            body = text[match.end():end].strip()
            records.append({"index": int(match.group(1)), "alt": "", "ocr": body})
    else:
        # X posts store plain per-image OCR blocks separated by blank lines.
        blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
        records = [
            {"index": i, "alt": "", "ocr": block}
            for i, block in enumerate(blocks, start=1)
        ]
    return records, (
        "this post was cached before per-slide metadata was kept; alt text "
        "is unavailable and alt/OCR may be merged into one block"
    )


def _vision_chunks(vision_text: str) -> dict[int, str]:
    """Split the vision pass output into per-image chunks.

    vision.py's prompt asks the CLI to answer per image under an
    'IMAGE N' heading; chunk N belongs to slide N.
    """
    matches = list(re.finditer(r"(?m)^IMAGE\s+(\d+)\s*$", vision_text or ""))
    chunks: dict[int, str] = {}
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(vision_text)
        chunks[int(match.group(1))] = vision_text[match.end():end].strip()
    return chunks


def _widest_available_section(available: schemas.SectionAvailability) -> str:
    for name in ("transcript", "caption", "vision", "slides"):
        if getattr(available, name):
            return name
    return "caption"


@mcp.tool()
def get_post(url: str) -> schemas.PostBrief:
    """Capped overview of one cached post. CHEAP - call get_post FIRST.

    One fast database read that returns: summary (~100 words), key
    points (max 5), verbatim quotes (max 3), tags, which sections exist
    (`available`), and which fields were cut (`truncated`, each naming
    the exact tool that returns the rest). Only escalate to
    get_post_section / get_post_slide / get_post_segments when this
    payload marks something truncated or missing.
    """
    post = _cached_post_or_raise(url)

    transcript_ok, transcript_note = _transcript_state(post)
    caption = (post.get("caption") or "").strip()
    slide_records, slides_note = _slide_records(post)
    vision_text = (post.get("vision") or "").strip()
    translation = (post.get("translation") or "").strip()
    segments = post.get("segments")

    available = schemas.SectionAvailability(
        caption=bool(caption),
        transcript=transcript_ok,
        slides=bool(slide_records),
        vision=bool(vision_text),
        translation=bool(translation),
        segments=bool(segments),
    )

    notes: list[str] = []
    if not caption:
        notes.append("caption: none on this post")
    if not transcript_ok:
        notes.append(f"transcript: {transcript_note}")
    if not segments:
        notes.append(
            "segments not available: this post was cached before segment "
            "timings were stored" if segments is None else
            "segments not available: no timed speech was captured for this "
            "post"
        )
    if slides_note:
        notes.append(slides_note)

    summary = (post.get("summary") or "").strip()
    if not summary:
        notes.append(
            "summary: none was generated for this post; read the sections "
            "directly"
        )

    truncated: list[schemas.TruncatedField] = []

    def _list_field(name: str, items: list[str], cap: int,
                    via_section: str) -> list[str]:
        if len(items) > cap:
            truncated.append(schemas.TruncatedField(
                field=name,
                reason=f"capped at {cap} items",
                full_via=f"get_post_section(url, section='{via_section}')",
            ))
            return items[:cap]
        return items

    widest = _widest_available_section(available)
    key_points = _list_field(
        "key_points", list(post.get("key_points") or []),
        _cfg.KEY_POINTS_MAX, widest,
    )
    quotes = _list_field(
        "quotes", list(post.get("quotes") or []), _cfg.QUOTES_MAX, widest,
    )

    media_type = post.get("media_type")
    slide_count = len(slide_records) if slide_records else None

    return schemas.PostBrief(
        url=post["url"],
        code=post.get("code") or "",
        source=post.get("source") or "",
        creator=post.get("creator") or "",
        posted_at=post.get("posted_at"),
        media_type=media_type,
        slide_count=slide_count,
        summary=summary,
        summary_confidence=post.get("confidence") or "low",
        key_points=key_points,
        quotes=quotes,
        tags=list(post.get("tags") or []),
        available=available,
        truncated=truncated,
        notes=notes,
    )


@mcp.tool()
def get_post_section(url: str, section: schemas.SectionName) -> schemas.Section:
    """One section of a post IN FULL, VERBATIM and UNCAPPED.

    section: transcript | caption | slides | vision | translation.
    This is the path for exact wording: ingredient lists, quantities,
    prices, URLs, code, step-by-step instructions. Summarizing corrupts
    those, so nothing is ever cut here. COSTLY relative to get_post -
    payload grows with the post length - so call get_post first and come
    here only for the sections you actually need.
    """
    post = _cached_post_or_raise(url)

    columns = {
        "caption": post.get("caption"),
        "transcript": post.get("transcript"),
        "slides": post.get("slides"),
        "vision": post.get("vision"),
        "translation": post.get("translation"),
    }
    raw = (columns.get(section) or "").strip()

    available = bool(raw)
    note = ""
    if not available:
        if section == "transcript":
            _, note = _transcript_state(post)
            if not note:
                note = f"no {section} stored for this post"
        elif section == "translation":
            note = (
                "no translation stored; Grok translations are captured "
                "only for x.com posts at ingest"
            )
        else:
            note = f"no {section} stored for this post"

    return schemas.Section(
        url=post["url"],
        section=section,
        text=(columns.get(section) or ""),
        available=available,
        note=note,
    )


@mcp.tool()
def get_post_slide(url: str, index: int) -> schemas.Slide:
    """One carousel slide by 1-based index: alt text, OCR, vision text.

    A 12-slide carousel never forces you to pull all 12: check
    slide_count on get_post, then fetch only the slides you need. Call
    get_post first.
    """
    post = _cached_post_or_raise(url)
    slide_records, slides_note = _slide_records(post)
    count = len(slide_records)

    if index < 1 or index > count:
        if count == 0:
            where = "this post has no carousel slides"
        elif index < 1:
            where = (
                f"slides are numbered 1 to {count}; indexes start at 1, "
                f"got {index}"
            )
        else:
            where = f"slide index out of range: this post has {count} slide(s)"
        return schemas.Slide(
            url=post["url"], index=index, slide_count=count,
            available=False,
            note=where,
        )

    record = next(r for r in slide_records if int(r.get("index", 0)) == index)
    chunk = _vision_chunks(post.get("vision") or "").get(index, "")

    notes = [slides_note] if slides_note else []
    if not chunk and (post.get("vision") or "").strip():
        notes.append(
            "no per-slide vision text matched this index; the full vision "
            "output is available via get_post_section(section='vision')"
        )

    return schemas.Slide(
        url=post["url"],
        index=index,
        slide_count=count,
        alt=record.get("alt") or "",
        ocr=record.get("ocr") or "",
        vision=chunk,
        available=True,
        note=" ".join(notes),
    )


@mcp.tool()
def get_post_segments(
    url: str, start_seconds: float = 0, end_seconds: float = 0
) -> schemas.Segments:
    """Timestamped speech segments for one video post.

    Returns every whisper segment as {start, end, text} with times in
    seconds. Pass start_seconds/end_seconds > 0 to keep only segments
    overlapping that window; the defaults return all of them. Use this
    to quote what was said AT a moment, e.g. when building clips. Call
    get_post first; `available.segments` says whether timings exist.
    """
    post = _cached_post_or_raise(url)
    stored = post.get("segments")

    if stored is None:
        return schemas.Segments(
            url=post["url"], count=0, segments=[], available=False,
            note=(
                "this post was cached before segment timings were stored; "
                "re-ingest it (force=true) to capture them"
            ),
        )
    if not stored:
        return schemas.Segments(
            url=post["url"], count=0, segments=[], available=False,
            note=(
                "no timed speech segments were captured for this post "
                "(the transcript came from subtitle files or there was "
                "no timed speech)"
            ),
        )

    selected = [
        s for s in stored
        if (not start_seconds or float(s.get("end", 0)) > start_seconds)
        and (not end_seconds or float(s.get("start", 0)) < end_seconds)
    ]
    return schemas.Segments(
        url=post["url"],
        count=len(selected),
        segments=[schemas.SpeechSegment(**s) for s in selected],
        available=True,
    )


@mcp.tool()
def reindex_search() -> dict:
    """Rebuild search indexes: embed any cached posts missing vectors.

    Run this after bulk imports or when search results seem to miss recent
    saves. Reports how many rows were embedded or skipped per indexer.
    """
    return search.reindex_search()


@mcp.tool()
def health_check() -> dict:
    """Report whether each external dependency is present and working.

    Checks ffmpeg, tesseract, yt-dlp, CUDA and the Whisper device setting,
    the resolved browser cookie source, instagram.com and x.com session
    cookies, and the cache database (path and row count). Never raises:
    every problem shows up as an 'error' field on the failing check.
    """
    report: dict = {}
    for name, check in _HEALTH_CHECKS:
        try:
            report[name] = check()
        except Exception as exc:
            report[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return report


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
