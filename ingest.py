"""Ingest Instagram saved folders and single posts into the cache.

Pipeline per post (see ig_api_report.md):
- media_type 2 (video): SRT subtitles if present, else Whisper on the
  audio-only file, with a Demucs vocals pass for low confidence
  licensed_music audio. yt-dlp stays as the fallback.
- media_type 8 (carousel) / 1 (image): per slide alt text plus tesseract OCR.
"""

import datetime
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time

import requests

import cache
import cookies
import cuda_compat
import ig_api
import tagging

LOW_CONFIDENCE_LOGPROB = -1.0
DOWNLOAD_ATTEMPTS = 2
YT_DLP_ATTEMPTS = 2


def log(message: str) -> None:
    print(f"[reel-watcher] ingest: {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Folder resolution
# ---------------------------------------------------------------------------

COLLECTION_CACHE_TTL_SECONDS = 600


def _collections_cache_path() -> str:
    return os.path.join(os.path.dirname(cache.cache_path()), "collections.json")


def _load_cached_collections() -> list[dict] | None:
    """Cached folder list, or None when missing, corrupt, or stale."""
    try:
        with open(_collections_cache_path(), encoding="utf-8") as handle:
            payload = json.load(handle)
        fetched_at = payload["fetched_at"]
        collections = payload["collections"]
    except Exception:
        return None
    if time.time() - fetched_at > COLLECTION_CACHE_TTL_SECONDS:
        return None
    return collections or None


def _save_cached_collections(collections: list[dict]) -> None:
    try:
        path = _collections_cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(
                {"fetched_at": time.time(), "collections": collections}, handle
            )
        os.replace(tmp, path)
    except OSError as exc:
        log(f"could not save collection cache: {exc}")


def _match_collection(collections: list[dict], lowered: str) -> dict | None:
    exact = [c for c in collections if c["name"].lower() == lowered]
    if exact:
        return exact[0]
    partial = [c for c in collections if lowered in c["name"].lower()]
    return partial[0] if partial else None


def resolve_collection(ref: str) -> dict:
    """Accepts folder name, collection URL, or numeric id.

    Returns {id, name, count}. Names are matched case-insensitively,
    exact match first, then substring. The full folder list comes from
    an on-disk cache (TTL 10 min) next to the cache database; a name
    that is not found triggers one refresh so new folders still resolve.
    Numeric ids and URLs never touch the listing endpoint.
    """
    ref = str(ref).strip()
    url_match = re.search(
        r"instagram\.com/saved/(?:collection|collections)/(\d+)", ref
    )
    if url_match:
        return {"id": url_match.group(1), "name": "", "count": 0}
    if ref.isdigit():
        return {"id": ref, "name": "", "count": 0}

    lowered = ref.lower()

    cached = _load_cached_collections()
    if cached is not None:
        match = _match_collection(cached, lowered)
        if match is not None:
            return match

    # No usable cache, or the name is newer than it: fetch fresh.
    collections = ig_api.list_collections()
    _save_cached_collections(collections)
    match = _match_collection(collections, lowered)
    if match is None:
        names = ", ".join(c["name"] for c in collections)
        raise RuntimeError(f"No saved folder matching {ref!r}. Folders: {names}")
    return match


# ---------------------------------------------------------------------------
# SRT handling (same overlap removal as server.py's _clean_srt)
# ---------------------------------------------------------------------------

def srt_to_text(content: str) -> str:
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
# Whisper
# ---------------------------------------------------------------------------

_whisper_model = None


def get_whisper():
    """Lazy singleton so importing ingest stays cheap."""
    global _whisper_model
    if _whisper_model is None:
        cuda_compat.ensure()
        import ctranslate2
        from faster_whisper import WhisperModel

        device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        compute_type = "float16" if device == "cuda" else "int8"
        model_name = "small" if device == "cuda" else "base"
        log(f"loading whisper {model_name} on {device}")
        _whisper_model = WhisperModel(
            model_name, device=device, compute_type=compute_type
        )
    return _whisper_model


def transcribe_audio(path: str) -> tuple[str, float]:
    """Whisper with built-in silero VAD.

    Returns (text, mean_avg_logprob). Empty text means VAD found no speech.
    """
    model = get_whisper()
    segments, _info = model.transcribe(path, vad_filter=True)
    texts: list[str] = []
    logprobs: list[float] = []
    for segment in segments:
        text = segment.text.strip()
        if text:
            texts.append(text)
            logprobs.append(segment.avg_logprob)
    if not texts:
        return "", 0.0
    return " ".join(texts), sum(logprobs) / len(logprobs)


# ---------------------------------------------------------------------------
# Demucs (optional extra)
# ---------------------------------------------------------------------------

def demucs_available() -> bool:
    try:
        import demucs  # noqa: F401
    except ImportError:
        return False
    return True


def separate_vocals(audio_path: str, workdir: str) -> str | None:
    """Run htdemucs two-stem separation, return the vocals stem path."""
    out_dir = os.path.join(workdir, "demucs")
    result = subprocess.run(
        [
            sys.executable, "-m", "demucs.separate",
            "-n", "htdemucs", "--two-stems", "vocals",
            "-o", out_dir, audio_path,
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        log(f"demucs failed: {result.stderr[-200:]}")
        return None
    stem_base = os.path.splitext(os.path.basename(audio_path))[0]
    for root, _dirs, files in os.walk(out_dir):
        if os.path.basename(root) == stem_base and "vocals.wav" in files:
            return os.path.join(root, "vocals.wav")
    return None


# ---------------------------------------------------------------------------
# Media downloads
# ---------------------------------------------------------------------------

def refetcher(pk):
    """Build a download refetch callback that re-pulls media JSON for pk."""

    def refetch(extract):
        def _refetch():
            try:
                fresh = ig_api.media_info(pk)
                return extract(fresh)
            except Exception as exc:
                log(f"could not refetch media {pk}: {exc}")
                return None
        return _refetch

    return refetch


def fetch_srt_text(media: dict, tmpdir: str) -> str | None:
    """Download video_subtitles_uri and convert to plain text."""
    uri = media.get("video_subtitles_uri")
    if not uri:
        return None
    dest = os.path.join(tmpdir, "subs.srt")
    try:
        ig_api.download(uri, dest, refetch=refetcher(media["pk"])(
            lambda m: m.get("video_subtitles_uri")
        ))
        return srt_to_text(open(dest, encoding="utf-8", errors="replace").read())
    except Exception as exc:
        log(f"SRT download failed for {media.get('code')}: {exc}")
        return None


def extract_audio(video_path: str, tmpdir: str) -> str | None:
    """ffmpeg audio extraction to 16k mono wav; None when ffmpeg is missing."""
    import shutil

    if not shutil.which("ffmpeg"):
        return None
    dest = os.path.join(tmpdir, "audio.wav")
    result = subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-ar", "16000", "-ac", "1", dest],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not os.path.isfile(dest):
        return None
    return dest


def get_audio_input(media: dict, tmpdir: str) -> str | None:
    """Best local audio file for Whisper.

    Prefers original_sound_info progressive_download_url (audio only,
    small); falls back to extracting audio from video_versions[0].
    """
    clips = media.get("clips_metadata") or {}
    sound_info = clips.get("original_sound_info") or {}
    direct_url = sound_info.get("progressive_download_url")
    if direct_url:
        dest = os.path.join(tmpdir, "original_sound.mp4")
        try:
            ig_api.download(direct_url, dest, refetch=refetcher(media["pk"])(
                lambda m: ((m.get("clips_metadata") or {})
                           .get("original_sound_info") or {})
                          .get("progressive_download_url")
            ))
            return dest
        except Exception as exc:
            log(f"audio-only download failed for {media.get('code')}: {exc}")

    versions = media.get("video_versions") or []
    if not versions:
        return None
    video_path = os.path.join(tmpdir, "video.mp4")
    try:
        ig_api.download(versions[0]["url"], video_path, refetch=refetcher(
            media["pk"]
        )(lambda m: ((m.get("video_versions") or [{}])[0].get("url"))))
    except Exception as exc:
        log(f"video download failed for {media.get('code')}: {exc}")
        return None
    extracted = extract_audio(video_path, tmpdir)
    return extracted or video_path


# ---------------------------------------------------------------------------
# Transcript decision tree
# ---------------------------------------------------------------------------

def music_label(media: dict) -> str:
    """'title - artist' best effort from clips_metadata.music_info."""
    info = (media.get("clips_metadata") or {}).get("music_info") or {}
    title = info.get("title") or info.get("song_name") or ""
    artist = info.get("artist") or info.get("display_artist") or ""
    if isinstance(info.get("ig_artist"), dict):
        artist = artist or info["ig_artist"].get("username") or ""
    return " - ".join(part for part in (title, artist) if part)


def transcribe_video_media(media: dict, tmpdir: str) -> tuple[str, int]:
    """Full ladder for media_type 2. Returns (transcript, needs_vision)."""
    code = media.get("code")

    # (a) Instagram's own SRT subtitles always win.
    srt = fetch_srt_text(media, tmpdir)
    if srt and srt.strip():
        return srt, 0

    # (b) Whisper on the audio track.
    clips = media.get("clips_metadata") or {}
    audio_type = clips.get("audio_type") or ""
    audio_path = get_audio_input(media, tmpdir)
    if audio_path is None:
        raise RuntimeError(f"no downloadable audio/video for {code}")

    transcript, mean_logprob = transcribe_audio(audio_path)

    # (c) VAD found no speech at all: likely a music-only reel.
    if not transcript.strip():
        label = music_label(media)
        placeholder = f"[music: {label}]" if label else "[music]"
        return placeholder, 1

    # (d) Speech but low confidence on licensed music: retry on isolated
    # vocals via Demucs when installed.
    if mean_logprob < LOW_CONFIDENCE_LOGPROB and audio_type == "licensed_music":
        if demucs_available():
            vocals = separate_vocals(audio_path, tmpdir)
            if vocals:
                vocal_text, vocal_logprob = transcribe_audio(vocals)
                if vocal_text.strip() and (
                    vocal_logprob >= mean_logprob
                    or len(vocal_text.split()) > len(transcript.split())
                ):
                    return vocal_text, 0
        return "[low confidence] " + transcript, 0

    return transcript, 0


# ---------------------------------------------------------------------------
# OCR (single image or one carousel slide)
# ---------------------------------------------------------------------------

def ocr_image(image_url: str) -> str:
    if not image_url:
        return ""
    import io

    import pytesseract
    from PIL import Image, ImageFilter, ImageOps

    headers = {
        "User-Agent": ig_api.USER_AGENT,
    }
    response = requests.get(image_url, headers=headers, timeout=15)
    response.raise_for_status()
    img = Image.open(io.BytesIO(response.content)).convert("L")
    img = ImageOps.autocontrast(img)
    img = img.filter(ImageFilter.SHARPEN)
    return pytesseract.image_to_string(img, config="--psm 6").strip()


def collect_image_urls(media: dict) -> list[str]:
    """Image URLs for the vision pass, straight from the media dict.

    Carousel: every slide. Video: cover / first frame. Single image:
    the post itself. All free API JSON, no browser involved.
    """
    if media.get("media_type") == 8:
        children = media.get("carousel_media") or [media]
    else:
        children = [media]

    urls: list[str] = []
    for child in children:
        url = ig_api.best_image_url(child)
        if not url and child is media:
            first_frame = (
                ((media.get("image_versions2") or {})
                 .get("additional_candidates") or {}).get("first_frame") or {}
            ).get("url")
            url = first_frame or ""
        if url:
            urls.append(url)
    return urls


def collect_slides(media: dict) -> list[dict]:
    """Per-slide alt text + OCR for carousels and single images.

    Carousel children carry accessibility_caption only in the
    /media/<pk>/info/ response, so fetch that when needed.
    """
    children = media.get("carousel_media")
    full = media
    if children is None:
        if media.get("media_type") == 8 and media.get("pk") is not None:
            # Carousel children carry accessibility_caption only in the
            # /media/<pk>/info/ response.
            full = ig_api.media_info(media["pk"])
            children = full.get("carousel_media") or [full]
        else:
            children = [media]

    slides: list[dict] = []
    for index, child in enumerate(children, start=1):
        alt = child.get("accessibility_caption") or ""
        ocr = ""
        try:
            ocr = ocr_image(ig_api.best_image_url(child))
        except Exception as exc:
            log(f"OCR failed on slide {index} of {full.get('code')}: {exc}")
        slides.append({"index": index, "alt": alt, "ocr": ocr})
    return slides


def format_slides(slides: list[dict]) -> str:
    blocks = []
    for slide in slides:
        lines = [f"[Slide {slide['index']}]"]
        if slide["alt"]:
            lines.append(slide["alt"])
        if slide["ocr"]:
            lines.append(slide["ocr"])
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# yt-dlp fallback
# ---------------------------------------------------------------------------

def _ytdlp(*args: str, url: str | None = None) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp"]
    if url and cookies.needs_cookies(url):
        cmd += cookies.ytdlp_cookie_args()
    return cmd + list(args)


def ytdlp_fallback(url: str, lang: str, tmpdir: str) -> tuple[str, int]:
    """yt-dlp path when video_versions is missing or downloads fail twice."""
    out_template = os.path.join(tmpdir, "%(id)s.%(ext)s")
    subprocess.run(
        _ytdlp(
            "--write-auto-sub", "--sub-lang", lang,
            "--skip-download", "--convert-subs", "srt",
            "--output", out_template, url,
            url=url,
        ),
        capture_output=True, text=True,
    )
    import glob

    srt_files = glob.glob(os.path.join(tmpdir, "*.srt"))
    if srt_files:
        text = srt_to_text(
            open(srt_files[0], encoding="utf-8", errors="replace").read()
        )
        if text.strip():
            return text, 0

    result = subprocess.run(
        _ytdlp("-x", "--audio-format", "wav", "--output",
               os.path.join(tmpdir, "fallback_audio.%(ext)s"), url,
               url=url),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return "", 0
    audio_files = glob.glob(os.path.join(tmpdir, "fallback_audio.*"))
    if not audio_files:
        return "", 0
    return transcribe_audio(audio_files[0])


# ---------------------------------------------------------------------------
# Per-post pipeline
# ---------------------------------------------------------------------------

def post_url(media: dict) -> str:
    code = media.get("code") or ""
    kind = "reel" if media.get("product_type") == "clips" else "p"
    return f"https://www.instagram.com/{kind}/{code}/"


def build_content(caption: str, transcript: str, slides: str) -> str:
    parts: list[str] = []
    if caption:
        parts.append(f"[Caption]\n{caption}")
    if transcript:
        parts.append(f"[Transcript]\n{transcript}")
    if slides:
        parts.append(f"[Slides]\n{slides}")
    return "\n\n".join(parts)


def process_media(media: dict, force: bool = False, lang: str = "en") -> dict:
    """One post through the pipeline. Returns a status record."""
    code = media.get("code") or ""
    url = post_url(media)
    media_type = media.get("media_type")

    cached = cache.cache_get(url)
    if cached and not force:
        return {"status": "skipped", "url": url, "code": code}

    caption = (media.get("caption") or {}).get("text") or ""
    creator = (media.get("user") or {}).get("username") or ""
    taken_at = media.get("taken_at")
    posted_at = (
        datetime.datetime.fromtimestamp(taken_at).strftime("%Y-%m-%d")
        if taken_at else None
    )

    with tempfile.TemporaryDirectory(prefix="reel-watcher-ig-") as tmpdir:
        transcript = ""
        needs_vision = 0
        slides_text = ""
        try:
            if media_type == 2:
                transcript, needs_vision = transcribe_video_media(media, tmpdir)
            elif media_type in (1, 8):
                slides = collect_slides(media)
                slides_text = format_slides(slides)
            else:
                log(f"unknown media_type {media_type} for {code}, treating as image")
                slides = collect_slides(media)
                slides_text = format_slides(slides)
        except RuntimeError as exc:
            # yt-dlp fallback when the API path has no downloadable media.
            log(f"API path failed for {code}: {exc}; trying yt-dlp")
            transcript_fallback, nv = ytdlp_fallback(url, lang, tmpdir)
            if not transcript_fallback.strip() and not slides_text:
                return {"status": "failed", "url": url, "code": code,
                        "error": str(exc)}
            transcript, needs_vision = transcript_fallback, nv

    if not transcript.strip() and not slides_text.strip():
        transcript = "[no speech]"

    content = build_content(caption, transcript, slides_text)
    tags = tagging.auto_tag(content)
    cache.cache_set(
        url,
        id=str(media.get("id") or media.get("pk") or ""),
        source="instagram",
        caption=caption,
        transcript=transcript,
        slides=slides_text,
        content=content,
        creator=creator,
        posted_at=posted_at,
        view_count=media.get("play_count") or media.get("ig_play_count"),
        tags=tags,
        needs_vision=needs_vision,
        like_count=media.get("like_count"),
        play_count=media.get("play_count"),
        saved_collection_ids=media.get("saved_collection_ids") or [],
        media_type=media_type,
        code=code,
        image_urls=collect_image_urls(media),
    )
    return {"status": "new", "url": url, "code": code}


def process_single_url(url: str, lang: str = "en", force: bool = False) -> dict:
    """A pasted instagram.com/p/<code>/ or /reel/<code>/ URL."""
    shortcode = ig_api.extract_shortcode(url)
    pk = ig_api.code_to_pk(shortcode)
    media = ig_api.media_info(pk)
    return process_media(media, force=force, lang=lang)


# ---------------------------------------------------------------------------
# Folder ingestion
# ---------------------------------------------------------------------------

def ingest_collection(
    ref: str,
    force: bool = False,
    lang: str = "en",
    limit: int | None = None,
) -> dict:
    """Ingest every post of one saved folder. Sequential, paginated fully.

    limit caps the number of posts processed for a quick first run;
    None ingests the whole folder.
    """
    collection = resolve_collection(ref)
    collection_id = collection["id"]
    log(f"ingesting collection {collection_id} ({collection['name'] or 'unnamed'})")

    summary = {
        "collection_id": collection_id,
        "total": 0, "new": 0, "skipped": 0, "failed": 0,
        "seconds": 0.0,
    }
    started = time.time()

    posts = ig_api.collection_posts(collection_id)
    if limit:  # falsy for None, 0, and negatives: all mean no cap
        posts = itertools.islice(posts, limit)
    for media in posts:
        summary["total"] += 1
        code = media.get("code")
        try:
            record = process_media(media, force=force, lang=lang)
        except Exception as exc:
            summary["failed"] += 1
            log(f"FAILED {code}: {exc}")
            continue
        summary[record["status"]] += 1
        log(
            f"{summary['total']}: {record['status']} {record['code']} "
            f"({post_url(media)})"
        )

    summary["seconds"] = round(time.time() - started, 1)
    log(
        f"done: {summary['total']} posts, {summary['new']} new, "
        f"{summary['skipped']} skipped, {summary['failed']} failed "
        f"in {summary['seconds']}s"
    )
    return summary
